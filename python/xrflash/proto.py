"""xrflash.proto -- reference client for a "network flash mode" bootloader.

The wire protocol is the one observed in the XR2010G AutoFlash client:
an unauthenticated JSON REST API served by a U-Boot build that owns raw
NAND/UBI access.  This module implements the *client* only; it never
retries a write and refuses to proceed when a receipt is missing.

Safety rules baked in (do not remove when porting):
  * writes are only accepted with a fresh task id and the current upload id;
  * a raw NAND write is aborted on "Skipping bad block";
  * every write must return its documented readback receipt;
  * backup uses the server's download lease (never a bare GET of the range);
  * timeouts abort, they never re-send.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional

READ_OUTAGE_S = 180.0          # tolerate this long without /api/task answers
DEFAULT_POLL_S = 0.5
MAX_UPLOAD_BYTES = 256 * 1024 * 1024
MAX_DOWNLOAD_SEGMENT = 4 * 1024 * 1024
ERASE_BLOCK = 128 * 1024       # NAND erase block on this class of device

ALLOWED_OPS = {
    "backup", "flash", "flash-bl2", "flash-uboot", "flash-board-data",
    "ubi-rebuild", "write", "reset",
}

BACKUP_READY_PHASES = {"backup-ready", "download", "downloading"}


class DeviceError(RuntimeError):
    """Protocol violation or device-reported failure. Never retried blindly."""


class ReceiptMissing(DeviceError):
    """Task finished but the mandatory readback receipt was not present."""


@dataclass
class DeviceInfo:
    model: str
    version: str
    ubi: bool
    rebuild: bool
    flash_bytes: int
    xr_restore: Optional[dict] = None


@dataclass
class Target:
    kind: str
    name: str
    size: int
    whole: bool = False


@dataclass
class Task:
    upload_id: int = 0
    state: str = ""
    busy: bool = False
    code: int = 0
    output: str = ""
    id: int = 0
    phase: str = ""
    download_id: int = 0
    download_size: int = 0
    progress_done: int = 0
    progress_total: int = 0
    raw: dict = field(default_factory=dict)


def _task_from_json(obj: dict) -> Task:
    def g(k, d=None):
        return obj.get(k, d)

    return Task(
        upload_id=int(g("upload_id", 0) or 0),
        state=str(g("state", "") or ""),
        busy=bool(g("busy", False)),
        code=int(g("code", 0) or 0),
        output=str(g("output", "") or ""),
        id=int(g("id", 0) or 0),
        phase=str(g("phase", "") or ""),
        download_id=int(g("download_id", 0) or 0),
        download_size=int(g("download_size", 0) or 0),
        progress_done=int(g("progress_done", 0) or 0),
        progress_total=int(g("progress_total", 0) or 0),
        raw=obj,
    )


class Http:
    """Tiny urllib wrapper: no proxies, no redirects, exact lengths."""

    def __init__(self, base: str, timeout: float = 30.0, bind_ip: Optional[str] = None):
        if not base.startswith("http://"):
            raise ValueError("base must be http://host[:port]")
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.bind_ip = bind_ip

    def _open(self, req: urllib.request.Request, timeout: Optional[float] = None):
        if self.bind_ip:
            # Windows/Linux: bind the source address of the outgoing socket.
            host, port = self._split()
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout or self.timeout)
            sock.bind((self.bind_ip, 0))
            sock.connect((host, port))
            raw = sock.makefile("rb")
            return raw, sock
        return urllib.request.urlopen(req, timeout=timeout or self.timeout)

    def _split(self):
        rest = self.base[len("http://"):]
        if "/" in rest:
            rest = rest.split("/", 1)[0]
        if ":" in rest:
            h, p = rest.rsplit(":", 1)
            return h, int(p)
        return rest, 80

    def request(self, method: str, path: str, body: Optional[bytes] = None,
                headers: Optional[dict] = None, timeout: Optional[float] = None):
        req = urllib.request.Request(self.base + path, data=body, method=method)
        req.add_header("User-Agent", "xrflash/1.0")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            resp = urllib.request.urlopen(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as e:
            detail = e.read(400).decode("utf-8", "replace")
            raise DeviceError(f"HTTP {e.code} on {method} {path}: {detail}") from None
        except socket.timeout:
            raise DeviceError(f"timeout on {method} {path}") from None
        return resp

    def get_json(self, path: str, timeout: Optional[float] = None) -> dict:
        with self.request("GET", path, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def post_json(self, path: str, obj: dict, timeout: Optional[float] = None) -> dict:
        body = json.dumps(obj, separators=(",", ":")).encode()
        with self.request("POST", path, body=body,
                          headers={"Content-Type": "application/json"}, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))


class RecoveryClient:
    def __init__(self, base: str, timeout: float = 30.0, poll: float = DEFAULT_POLL_S,
                 bind_ip: Optional[str] = None, log: Optional[Callable[[str], None]] = None):
        self.http = Http(base, timeout=timeout, bind_ip=bind_ip)
        self.poll = poll
        self.log = log or (lambda s: None)
        self._gate = False  # one operation at a time, like the reference client

    # ---------------- discovery ----------------
    def probe(self) -> DeviceInfo:
        d = self.http.get_json("/api/device")
        info = DeviceInfo(
            model=str(d.get("model", "")),
            version=str(d.get("version", "")),
            ubi=bool(d.get("ubi", False)),
            rebuild=bool(d.get("rebuild", False)),
            flash_bytes=int(d.get("flash_bytes", 0) or 0),
            xr_restore=d.get("xr_restore"),
        )
        if not info.model:
            raise DeviceError("device advertisement has no model")
        return info

    def storage(self) -> list[Target]:
        d = self.http.get_json("/api/storage")
        out = []
        for t in d.get("targets", []):
            size = int(t.get("size", -1))
            if size < 0:
                raise DeviceError("negative target size")
            out.append(Target(kind=str(t.get("kind", "")), name=str(t.get("name", "")),
                              size=size, whole=bool(t.get("whole", False))))
        return out

    def find_target(self, kind: str, name: str) -> Target:
        hits = [t for t in self.storage() if t.kind == kind and t.name == name]
        if len(hits) != 1:
            raise DeviceError(f"target {kind}:{name} missing or ambiguous ({len(hits)} matches)")
        return hits[0]

    def task(self) -> Task:
        return _task_from_json(self.http.get_json("/api/task"))

    # ---------------- upload ----------------
    def upload(self, path: str, on_progress=None) -> int:
        size = os.path.getsize(path)
        if size <= 0 or size > MAX_UPLOAD_BYTES:
            raise DeviceError(f"upload size {size} outside 1..{MAX_UPLOAD_BYTES}")
        before = self.task()
        self._require_idle(before)
        sent = 0

        class Body:
            def __init__(self, f):
                self.f = f

            def read(self, n=-1):
                nonlocal sent
                b = self.f.read(n)
                sent += len(b)
                if on_progress and sent == size:
                    on_progress(sent, size)
                return b

        f = open(path, "rb")
        try:
            req = urllib.request.Request(self.http.base + "/api/upload", data=Body(f), method="POST")
            req.add_header("Content-Type", "application/octet-stream")
            req.add_header("Content-Length", str(size))
            req.add_header("User-Agent", "xrflash/1.0")
            with urllib.request.urlopen(req, timeout=max(300.0, size / 1024 / 1024)) as r:
                t = _task_from_json(json.loads(r.read().decode()))
        finally:
            f.close()
        if t.code != 0 or t.busy or t.state != "idle" or t.phase != "ready" or t.upload_id <= 0:
            raise DeviceError(f"upload not acknowledged cleanly: {t.raw}")
        if t.upload_id == before.upload_id:
            raise DeviceError("upload_id did not advance (stale acknowledgement)")
        return t.upload_id

    # ---------------- task runner ----------------
    def run_task(self, body: dict, timeout: float, allow_raw_write: bool = False,
                 on_state=None) -> Task:
        op = body.get("operation")
        if op not in ALLOWED_OPS:
            raise DeviceError(f"operation {op!r} not in protocol whitelist")
        if op == "backup":
            raise DeviceError("use backup() to consume the download lease")
        if op == "write" and not allow_raw_write:
            raise DeviceError("raw writes need allow_raw_write")
        before = self.task()
        self._require_idle(before)
        uid = int(body.get("upload_id", 0) or 0)
        if op.startswith("flash") or op == "write":
            if uid == 0 or uid != before.upload_id:
                raise DeviceError("write task does not reference the current upload")
        t = _task_from_json(self.http.post_json("/api/task", body))
        if t.id <= 0 or t.id == before.id:
            raise DeviceError(f"task not acknowledged with a fresh id: {t.raw}")
        if t.code != 0:
            raise DeviceError(f"device rejected {op}: code={t.code} {t.output[:200]!r}")
        expect = t.id
        started = time.time()
        outage_since = None
        while True:
            if on_state:
                on_state(t)
            if t.id != expect:
                raise DeviceError("task id changed while waiting")
            if t.code != 0 or t.state in ("error", "failed"):
                raise DeviceError(f"task {t.id} failed: code={t.code} state={t.state} out={t.output[:200]!r}")
            if not t.busy and t.state == "done":
                return t
            if not t.busy and t.state == "idle":
                raise DeviceError("idle is not proof of completion")
            if time.time() - started >= timeout:
                raise DeviceError(f"task {t.id} did not finish in {timeout}s; state uncertain, not retried")
            time.sleep(self.poll)
            try:
                t = self.task()
                outage_since = None
            except DeviceError:
                outage_since = outage_since or time.time()
                if time.time() - outage_since > READ_OUTAGE_S:
                    raise

    # ---------------- backup ----------------
    def backup(self, kind: str, name: str, offset: int, size: int, out_path: str,
               segment: int = 1024 * 1024, timeout: float = 1800.0,
               on_progress=None) -> dict:
        if kind not in ("mtd", "ubi"):
            raise DeviceError("backup kind must be mtd or ubi")
        if segment <= 0 or segment > MAX_DOWNLOAD_SEGMENT:
            raise DeviceError("segment size out of range")
        target = self.find_target(kind, name)
        if kind == "ubi" and offset != 0:
            raise DeviceError("ubi backup must start at 0")
        if kind == "mtd" and (offset < 0 or offset > target.size or size > target.size - offset):
            raise DeviceError("backup range exceeds target")
        expected = size or (target.size - offset)
        if expected <= 0:
            raise DeviceError("empty backup cannot get a lease")

        before = self.task()
        self._require_idle(before)
        t = _task_from_json(self.http.post_json("/api/task", {
            "operation": "backup", "upload_id": 0, "kind": kind,
            "target": name, "offset": offset, "size": size,
        }))
        if t.id <= 0 or t.id == before.id:
            raise DeviceError("backup acknowledgement has a stale task id")
        task_id = t.id

        deadline = time.time() + timeout
        while True:
            self._require_backup_ready(t, task_id, expected)
            break
        h = hashlib.sha256()
        pos = 0
        os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
        with open(out_path, "wb") as f:
            while pos < expected:
                n = min(segment, expected - pos)
                path = f"/api/download/{task_id}/{pos}/{n}"
                with self.http.request("GET", path,
                                       headers={"Accept": "application/octet-stream"}) as r:
                    ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    clen = r.headers.get("Content-Length")
                    cenc = r.headers.get("Content-Encoding")
                    if ctype != "application/octet-stream":
                        raise DeviceError(f"segment content-type {ctype!r} != octet-stream")
                    if clen is None or int(clen) != n:
                        raise DeviceError(f"segment length {clen} != {n}")
                    if cenc not in (None, "", "identity"):
                        raise DeviceError(f"segment Content-Encoding {cenc!r} not allowed")
                    left = n
                    while left:
                        chunk = r.read(min(65536, left))
                        if not chunk:
                            raise DeviceError("segment truncated")
                        f.write(chunk)
                        h.update(chunk)
                        left -= len(chunk)
                    if r.read(1):
                        raise DeviceError("segment has excess bytes")
                pos += n
                if on_progress:
                    on_progress(pos, expected)
                t = self._task_with_retry(deadline)
                if t.id != task_id or t.code != 0:
                    raise DeviceError("backup task changed while downloading")
                if pos < expected:
                    self._require_backup_ready(t, task_id, expected)
                    continue
                ok = False
                for _ in range(10):
                    if t.state == "done" and not t.busy and t.download_id == 0:
                        ok = True
                        break
                    time.sleep(self.poll)
                    t = self._task_with_retry(deadline)
                    if t.id != task_id:
                        raise DeviceError("backup task changed while closing the lease")
                if not ok:
                    raise DeviceError("final download did not invalidate its lease")
        digest = h.hexdigest()
        return {"task_id": task_id, "target": f"{kind}:{name}", "offset": offset,
                "length": expected, "sha256": digest, "file": out_path}

    def _task_with_retry(self, deadline: float) -> Task:
        outage = None
        while True:
            try:
                return self.task()
            except DeviceError:
                outage = outage or time.time()
                if time.time() - outage > READ_OUTAGE_S or time.time() > deadline:
                    raise
                time.sleep(self.poll)

    @staticmethod
    def _require_backup_ready(t: Task, task_id: int, size: int):
        ok = (t.state == "done" and t.busy and t.phase in BACKUP_READY_PHASES
              and t.download_id == task_id and t.download_size == size)
        if not ok:
            raise DeviceError(f"backup lease missing/expired: {t.raw}")

    @staticmethod
    def _require_idle(t: Task):
        if t.busy or t.code != 0 or t.state not in ("idle", "done"):
            raise DeviceError(f"device busy or failed: {t.raw}")

    # ---------------- convenience wrappers ----------------
    REQUIRED_UPLOAD = {
        "flash": "Firmware written to UBI volume 'fit'; readback CRC ",
        "flash-uboot": "FIP written and verified (",
        "flash-bl2": "BL2 written and verified",
        "flash-board-data": "Wrote and verified ",
    }

    def flash_file(self, op: str, path: str, timeout: float, extra: Optional[dict] = None,
                   on_progress=None) -> Task:
        if op not in self.REQUIRED_UPLOAD:
            raise DeviceError(f"unsupported flash op {op}")
        uid = self.upload(path, on_progress=on_progress)
        body = {"operation": op, "upload_id": uid}
        body.update(extra or {})
        t = self.run_task(body, timeout)
        out = t.output or ""
        receipt = self.REQUIRED_UPLOAD[op]
        if receipt not in out:
            raise ReceiptMissing(f"{op}: task done but no receipt {receipt!r}: {out[:300]!r}")
        return t

    def write_raw(self, target: str, offset: int, path: str, timeout: float) -> Task:
        if target != "spi-nand0":
            raise DeviceError("only the whole raw MTD 'spi-nand0' may be written raw")
        size = os.path.getsize(path)
        if size <= 0 or offset < 0 or offset % ERASE_BLOCK or size % ERASE_BLOCK:
            raise DeviceError("raw write must be erase-block aligned (128 KiB)")
        uid = self.upload(path)
        t = self.run_task({"operation": "write", "upload_id": uid, "kind": "mtd",
                           "target": target, "offset": offset, "size": size},
                          timeout, allow_raw_write=True)
        out = t.output or ""
        if "Skipping bad block" in out:
            raise DeviceError(f"raw write at {offset:#x}: device reports 'Skipping bad block'; "
                              "this window must not be re-sent (data would shift)")
        if "Wrote and verified" not in out:
            raise DeviceError(f"raw write at {offset:#x} has no readback receipt")
        return t

    def reset(self):
        try:
            self.http.post_json("/api/task", {"operation": "reset", "upload_id": 0}, timeout=5.0)
        except DeviceError:
            pass  # a rebooting device is expected to drop the reply

    # ---------------- whole-chip physical restore (xr_restore v2) ----------------
    # Mirrors the observed contract: a read-only precheck sweep, then 1 MiB data
    # windows from 2 MiB upward, then the single 2 MiB boot window LAST.  Every
    # window is dual-hash verified by the device; a mismatch is terminal.
    def restore_v2(self, image_path: str, timeout: float = 3600.0,
                   allow_nonstandard_geometry: bool = False, on_progress=None) -> dict:
        device = self.probe()
        adv = device.xr_restore or {}
        if int(adv.get("version", 0)) != 2:
            raise DeviceError(f"device does not advertise xr_restore v2: {adv}")
        if not adv.get("enabled"):
            raise DeviceError("device advertises xr_restore v2 as disabled")
        dev_b = int(adv.get("device_bytes", 0))
        erase = int(adv.get("erase_bytes", 0))
        page = int(adv.get("page_bytes", 0))
        data_win = int(adv.get("data_max_window", 0))
        boot_win = int(adv.get("boot_window", 0))
        if not allow_nonstandard_geometry:
            if (dev_b, erase, page, data_win, boot_win) != (FLASH_BYTES, ERASE_BLOCK, 2048,
                                                           1048576, 2097152):
                raise DeviceError(f"unexpected xr_restore geometry "
                                  f"{dev_b}/{erase}/{page}/{data_win}/{boot_win}")
        if dev_b != device.flash_bytes or not adv.get("boot_last"):
            raise DeviceError("inconsistent xr_restore geometry advertisement")
        if erase % page or dev_b % erase or boot_win % erase or data_win % erase:
            raise DeviceError("xr_restore window/erase geometry is not aligned")

        size = os.path.getsize(image_path)
        if size != dev_b:
            raise DeviceError(f"backup image is {size} bytes; the device is {dev_b}")

        targets = [t for t in self.storage()
                   if t.kind == "mtd" and t.whole and t.size == dev_b]
        if len(targets) != 1:
            raise DeviceError("storage catalog does not expose exactly one whole MTD")
        target = targets[0].name

        session = 0
        while session == 0:
            session = int.from_bytes(os.urandom(8), "little") >> 1

        with open(image_path, "rb") as f:
            boot = f.read(boot_win)
        boot_digest = hashlib.sha256(boot).hexdigest()

        t = self.task()
        self._require_idle(t)
        open_body = {"operation": "physical-open", "upload_id": t.upload_id,
                     "session": session, "target": target,
                     "offset": boot_win, "end": dev_b}
        reply = self.http.post_json("/api/task", open_body)
        p = self._physical(reply)
        if (reply.get("id") != t.id + 1 or reply.get("state") != "queued"
                or not reply.get("busy") or reply.get("phase") != "queued"
                or reply.get("code") != 0 or p["session"] != 0):
            raise DeviceError(f"physical-open was not freshly queued: {reply}")
        task_id = int(reply["id"])
        upload_id = int(reply["upload_id"])
        p = self._physical(self._wait_physical(task_id, upload_id, session, timeout))
        if not (p["state"] == 0 and p["offset"] == 0 and p["length"] == 0
                and p["next_offset"] == boot_win and not p["boot_done"]
                and p["sha256"] == "0" * 64 and p["readback_sha256"] == "0" * 64):
            raise DeviceError(f"open receipt is not a clean precheck sweep: {p}")

        offset = boot_win
        windows = 0
        with open(image_path, "rb") as f:
            while offset < dev_b:
                n = min(data_win, dev_b - offset)
                if n % erase:
                    raise DeviceError(f"window at {offset:#x} is not erase aligned")
                f.seek(offset)
                chunk = f.read(n)
                if len(chunk) != n:
                    raise DeviceError("short read from backup image")
                digest = hashlib.sha256(chunk).hexdigest()
                up = self._post_bytes(f"/api/physical-upload?session={session}", chunk)
                if (up.get("id") != task_id or up.get("upload_id") != upload_id + 1
                        or up.get("state") != "idle" or up.get("phase") != "ready"
                        or up.get("busy") or up.get("code") != 0):
                    raise DeviceError(f"window upload not the exact next staged upload: {up}")
                upload_id = int(up["upload_id"])
                body = {"operation": "physical-window", "upload_id": upload_id,
                        "session": session, "target": target, "offset": offset,
                        "size": n, "sha256": digest}
                reply = self.http.post_json("/api/task", body)
                p = self._physical(reply)
                if (reply.get("id") != task_id + 1 or reply.get("upload_id") != upload_id
                        or reply.get("state") != "queued" or not reply.get("busy")
                        or reply.get("phase") != "queued" or reply.get("code") != 0
                        or p["offset"] != offset or p["length"] != n or p["sha256"] != digest
                        or p["next_offset"] != offset or p["boot_done"]):
                    raise DeviceError(f"window task did not stage this window: {reply}")
                task_id = int(reply["id"])
                p = self._physical(self._wait_physical(task_id, upload_id, session, timeout))
                if not (p["state"] == 4 and p["offset"] == offset and p["length"] == n
                        and p["next_offset"] == offset + n and not p["boot_done"]
                        and p["sha256"] == digest and p["readback_sha256"] == digest):
                    raise DeviceError(f"window receipt is not dual-hash verified: {p}")
                offset = p["next_offset"]
                windows += 1
                if on_progress:
                    on_progress(offset, dev_b)
            if offset != dev_b:
                raise DeviceError("data scope did not end at the device boundary")

        up = self._post_bytes(f"/api/upload-boot?session={session}", boot)
        if (up.get("id") != task_id or up.get("upload_id") != upload_id + 1
                or up.get("state") != "idle" or up.get("phase") != "ready"
                or up.get("busy") or up.get("code") != 0):
            raise DeviceError(f"boot upload rejected at incomplete coverage: {up}")
        upload_id = int(up["upload_id"])
        reply = self.http.post_json("/api/task", {
            "operation": "physical-boot", "upload_id": upload_id, "session": session,
            "target": target, "sha256": boot_digest})
        p = self._physical(reply)
        if (reply.get("id") != task_id + 1 or reply.get("upload_id") != upload_id
                or reply.get("state") != "queued" or not reply.get("busy")
                or reply.get("phase") != "queued" or reply.get("code") != 0
                or p["offset"] != 0 or p["length"] != boot_win
                or p["sha256"] != boot_digest or p["next_offset"] != dev_b):
            raise DeviceError(f"boot task did not stage the single full window: {reply}")
        task_id = int(reply["id"])
        p = self._physical(self._wait_physical(task_id, upload_id, session, timeout))
        if not (p["boot_done"] and p["state"] == 4 and p["offset"] == 0
                and p["length"] == boot_win and p["sha256"] == boot_digest
                and p["readback_sha256"] == boot_digest and p["next_offset"] == dev_b):
            raise DeviceError(f"terminal boot_done receipt missing: {p}")
        return {"session": session, "target": target, "windows": windows,
                "data_bytes": dev_b - boot_win, "boot_sha256": boot_digest,
                "task_id": task_id, "upload_id": upload_id}

    def _post_bytes(self, path: str, data: bytes) -> dict:
        with self.http.request("POST", path, body=data,
                               headers={"Content-Type": "application/octet-stream",
                                        "Content-Length": str(len(data))},
                               timeout=300.0) as r:
            return json.loads(r.read().decode())

    @staticmethod
    def _physical(obj: dict) -> dict:
        p = obj.get("physical")
        if not isinstance(p, dict):
            raise DeviceError("reply has no physical receipt")
        if int(p.get("version", 0)) != 2:
            raise DeviceError("physical.version must be 2")
        return {
            "session": int(p.get("session", 0)),
            "state": int(p.get("state", -1)),
            "offset": int(p.get("offset", -1)),
            "length": int(p.get("length", -1)),
            "next_offset": int(p.get("next_offset", -1)),
            "boot_done": bool(int(p.get("boot_done", 0))),
            "sha256": str(p.get("sha256", "")),
            "readback_sha256": str(p.get("readback_sha256", "")),
        }

    def _wait_physical(self, task_id: int, upload_id: int, session: int, timeout: float) -> dict:
        started = time.time()
        while True:
            t = self.task()
            if int(t.id) != task_id or int(t.upload_id) != upload_id:
                raise DeviceError("physical task/upload identity drifted; no resend")
            p = self._physical(t.raw)
            if t.code != 0 or p["session"] != session:
                raise DeviceError(f"physical task failed: {t.raw}")
            if p["state"] in (2, 3):
                raise DeviceError(f"physical transaction rejected/uncertain (state={p['state']})")
            if not t.busy:
                if t.state != "done" or t.phase != "done":
                    raise DeviceError("completion not proven by done/done")
                return t.raw
            if time.time() - started > timeout:
                raise DeviceError("physical task timeout; session is terminal, not retried")
            time.sleep(self.poll)