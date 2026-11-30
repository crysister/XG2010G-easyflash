#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""XG2010G 刷机工具箱 — 单文件版（Python 3.9+ / Tkinter）。

包含：刷机模式协议客户端、原厂页面上传、免拆引导建包、PC 端备份监听、图形界面。
不依赖任何第三方库，不访问任何服务器。

用法：
    双击运行                                  打开图形界面
    python XG2010G_Toolkit.pyw --selftest     内置自检（不需要硬件）
    python XG2010G_Toolkit.pyw --help
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import ipaddress
import json
import os
import queue
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import zlib
from dataclasses import dataclass, field
from typing import Callable, Optional

import tkinter as tk
from tkinter import BooleanVar, StringVar, Tk, filedialog, messagebox, ttk



# ======================================================================
# proto.py
# ======================================================================

"""xrflash.proto -- reference client for a "network flash mode" bootloader.

The wire protocol is the one observed in the XG2010G AutoFlash client:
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


# ======================================================================
# stockweb.py
# ======================================================================

"""xrflash.stockweb -- talk to the *stock* web UI (local only, no cloud).

Only three requests are needed, and they are the OEM's own documented flows:

  POST /cgi/cgi_action                     username=admin&password=<label pwd>
                                           -> Set-Cookie: Session-Id=...
  POST /cgi/cgi_set?Object=Device.X_AXON_Upgrade.Upgrade.4.&Operation=Modify
       &State=UPG_REQ&FileType=VENDOR_CFG  multipart file field "File"
  POST /cgi/cgi_action                     Action=Reboot

The TLS certificate is self-signed on these boxes, so the peer certificate is
captured and (optionally) pinned by SHA-256 after the handshake.  No licence
server, no asset download, no external service is contacted.
"""

import hashlib
import http.client
import os
import socket
import ssl
import sys
import time
import urllib.parse

UPLOAD_PATH = ("/cgi/cgi_set?Object=Device.X_AXON_Upgrade.Upgrade.4."
               "&Operation=Modify&State=UPG_REQ&FileType=VENDOR_CFG")


class StockError(RuntimeError):
    pass


class StockClient:
    def __init__(self, host="192.168.0.1", port=443, tls=True, timeout=60.0,
                 source_ip=None, pin=None, log=print):
        self.host = host
        self.port = port
        self.tls = tls
        self.timeout = timeout
        self.source_ip = source_ip
        self.pin = (pin or "").lower() or None
        self.log = log
        self.session = None
        self.fingerprint = None

    # -- low level ---------------------------------------------------------
    def _connect(self):
        if self.source_ip:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            sock.bind((self.source_ip, 0))
            sock.connect((self.host, self.port))
            raw = sock
        else:
            raw = socket.create_connection((self.host, self.port), self.timeout)
        if not self.tls:
            return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout), raw
        if self.pin:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        else:
            ctx = ssl._create_unverified_context()
        s = ctx.wrap_socket(raw, server_hostname=self.host)
        der = s.getpeercert(binary_form=True)
        self.fingerprint = hashlib.sha256(der).hexdigest() if der else None
        if self.pin and self.fingerprint != self.pin:
            raise StockError(f"certificate pin mismatch: {self.fingerprint} != {self.pin}")
        return http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=ctx), s

    def _request(self, method, path, body=None, headers=None):
        conn, sock = self._connect()
        try:
            if self.tls and getattr(conn, "sock", None) is None:
                conn.sock = sock
            h = {"User-Agent": "xrflash/1.0", "X-Requested-With": "XMLHttpRequest",
                 "Connection": "close"}
            h.update(headers or {})
            if self.session:
                h["Cookie"] = f"Session-Id={self.session}"
            conn.request(method, path, body=body, headers=h)
            resp = conn.getresponse()
            data = resp.read(1 << 20)
            return resp.status, dict(resp.getheaders()), data
        finally:
            try:
                conn.close()
            except Exception:
                pass

    # -- flows -------------------------------------------------------------
    def probe(self) -> dict:
        status, headers, body = self._request("GET", "/")
        return {"status": status, "fingerprint": self.fingerprint,
                "server": headers.get("Server"), "bytes": len(body),
                "looks_like_axon": b"login" in body.lower() or b"axon" in body.lower()}

    def login(self, password: str) -> str:
        body = f"username=admin&password={password}".encode()
        status, headers, data = self._request(
            "POST", "/cgi/cgi_action", body,
            {"Content-Type": "text/plain; charset=UTF-8"})
        if status == 444:
            raise StockError("wrong admin password (HTTP 444)")
        if status not in (200, 302, 303):
            raise StockError(f"login rejected: HTTP {status} {data[:120]!r}")
        cookie = headers.get("Set-Cookie", "")
        for part in cookie.split(","):
            part = part.strip()
            if part.startswith("Session-Id="):
                self.session = part.split(";", 1)[0].split("=", 1)[1].strip()
                break
        if not self.session:
            raise StockError(f"login returned no Session-Id (HTTP {status})")
        return self.session

    def upload_vendor_config(self, bundle_path: str, filename="backup.tar.gz") -> dict:
        if not self.session:
            raise StockError("login first")
        boundary = "----xrflash%08x" % int(time.time())
        with open(bundle_path, "rb") as f:
            payload = f.read()
        head = (f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="File"; filename="{filename}"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n").encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        body = head + payload + tail
        status, headers, data = self._request(
            "POST", UPLOAD_PATH, body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}",
             "Content-Length": str(len(body))})
        text = data.decode("utf-8", "replace").strip()
        ok = status == 200 and "success" in text.lower()
        return {"status": status, "accepted": ok, "response": text[:200],
                "bytes": len(payload)}

    def reboot(self) -> str:
        status, headers, data = self._request(
            "POST", "/cgi/cgi_action", b"Action=Reboot",
            {"Content-Type": "text/plain; charset=UTF-8"})
        if status == 444:
            raise StockError("session expired; reboot not sent")
        return f"HTTP {status}"

    def wait_down(self, timeout=120.0) -> bool:
        """Wait until the web UI stops answering (the device rebooted)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                s = socket.create_connection((self.host, self.port), 3.0)
                s.close()
            except OSError:
                return True
            time.sleep(1.0)
        return False


# ======================================================================
# bootstrap.py
# ======================================================================

"""xrflash.bootstrap -- local, server-free bootstrap for the stock XG2010G.

Mechanism (all local, nothing downloaded):

  stock web UI  --(admin password)-->  POST /cgi/cgi_set?Object=Device.X_AXON_Upgrade...
                                        FileType=VENDOR_CFG  (multipart, file="backup.tar.gz")

  The AXON platform manager hands that archive to /sbin/sysupgrade -r, whose
  implementation is literally `tar -C / -xzf "$file"` as root.  So the archive
  is a root file write.  It carries

      etc/init.d/S99xrflash      -> runs once at the next boot
      etc/xrflash/run.sh         -> verify images, optional backup, write flash
      etc/xrflash/plan.sh        -> the generated plan (no JSON parser needed)
      etc/xrflash/img/*          -> the user's own U-Boot / firmware

  The runner never writes anything unless every image hash matches, and the
  first run is a harmless probe (writes one marker file) so a user can confirm
  the channel works before a bootloader write is attempted.
"""

import hashlib
import secrets
import io
import json
import os
import socket
import struct
import sys
import tarfile
import time

MARKER_DIR = "etc/xrflash"
INIT_PATH = "etc/init.d/S99xrflash"

INIT_SCRIPT = """#!/bin/sh /etc/rc.common
# xrflash bootstrap -- generated, safe to delete
START=99

start() {
	[ -x /etc/xrflash/run.sh ] && /etc/xrflash/run.sh &
}
"""

RUNNER = r"""#!/bin/sh
# xrflash bootstrap runner (generated). Runs once, as root, from /etc/init.d/S99xrflash.
BASE=${XRFLASH_BASE:-/etc/xrflash}
ROOT=${XRFLASH_ROOT:-}
IMG=$BASE/img
STATE=$BASE/state
LOG=$BASE/log.txt
PC_IP=${XRFLASH_PC_IP:-__PC_IP__}
PC_PORT=${XRFLASH_PC_PORT:-__PC_PORT__}
MODE="__MODE__"
RUN_ID="__RUN_ID__"
DO_BACKUP="__DO_BACKUP__"
DO_REBOOT="__DO_REBOOT__"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> $LOG; }

[ -d "$STATE" ] || mkdir -p "$STATE"
[ -f "$STATE/done" ] && [ "$(cat "$STATE/done" 2>/dev/null)" = "$RUN_ID" ] && exit 0
[ -f "$STATE/running" ] && exit 0
touch "$STATE/running"
log "=== xrflash bootstrap start (mode=$MODE), uname: $(uname -a 2>/dev/null) ==="

sha256() { sha256sum "$1" 2>/dev/null | cut -d' ' -f1; }

# ---- stage 1: optional backup of raw partitions, streamed to the PC --------
if [ "$DO_BACKUP" = "1" ]; then
	log "backup: streaming mtd partitions to $PC_IP:$PC_PORT"
	ok=1
	for mtd in /sys/class/mtd/mtd[0-9]*; do
		[ -r "$mtd/name" ] || continue
		name=$(cat "$mtd/name")
		size=$(cat "$mtd/size")
		dev=/dev/mtdblock$(basename "$mtd" | sed "s/mtd//"); [ -e "$dev" ] || dev=/dev/$(basename "$mtd")
		[ -b "$dev" ] || [ -c "$dev" ] || continue
		log "backup: $name ($size bytes) from $dev"
		sum=$(dd if="$dev" bs=65536 2>/dev/null | sha256sum | cut -d' ' -f1)
		if [ -z "$sum" ]; then log "backup: cannot hash $name"; ok=0; break; fi
		{ printf 'XB1 %s %s %s\n' "$name" "$size" "$sum"; \
		  dd if="$dev" bs=65536 2>/dev/null; } | nc -w 120 "$PC_IP" "$PC_PORT" || ok=0
		[ "$ok" = "1" ] || { log "backup: send failed for $name"; break; }
	done
	if [ "$ok" = "1" ]; then
		printf 'XB1 end 0 %s\n' "0000000000000000000000000000000000000000000000000000000000000000" | nc -w 10 "$PC_IP" "$PC_PORT" || true
		log "backup: complete"
	else
		log "backup FAILED; refusing to touch flash"
		rm -f "$STATE/running"
		touch "$STATE/backup-failed"
		exit 1
	fi
fi

# ---- stage 2: verify every image before the first write ---------------------
verify_one() {
	file=$1; want=$2
	[ -f "$file" ] || { log "missing image $file"; return 1; }
	got=$(sha256 "$file")
	[ "$got" = "$want" ] || { log "hash mismatch for $file: got $got want $want"; return 1; }
	log "verified $(basename "$file") ($(wc -c < "$file") bytes)"
	return 0
}

IMAGE_COUNT="__IMAGE_COUNT__"
if [ "$IMAGE_COUNT" -gt 0 ]; then
	. $BASE/plan.sh
	i=0
	while [ "$i" -lt "$IMAGE_COUNT" ]; do
		eval "f=\$IMG_FILE_$i; h=\$IMG_SHA_$i"
		verify_one "$IMG/$f" "$h" || { log "aborting before any write"; rm -f "$STATE/running"; touch "$STATE/verify-failed"; exit 1; }
		i=$((i + 1))
	done
fi

if [ "$MODE" = "probe" ]; then
	{
		echo "xrflash probe ok"
		echo "date: $(date)"
		echo "uname: $(uname -a)"
		echo "mtd:"
		cat /proc/mtd 2>/dev/null
		echo "ubi:"
		cat /proc/partitions 2>/dev/null
	} > "$STATE/probe.txt"
	log "probe written to $STATE/probe.txt; no flash was touched"
	if [ -n "$PC_IP" ]; then
		printf 'XB1 ping 0 %s\n' "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" | nc -w 5 "$PC_IP" "$PC_PORT" 2>/dev/null || true
		log "probe ping sent to $PC_IP:$PC_PORT"
	fi
	if [ "$DO_REBOOT" = "1" ]; then
		sync; log "rebooting"; sleep 2; reboot
	fi
	echo "$RUN_ID" > "$STATE/done"; rm -f "$STATE/running"
	exit 0
fi

# ---- stage 3: writes --------------------------------------------------------
. $BASE/plan.sh
i=0
while [ "$i" -lt "$IMAGE_COUNT" ]; do
	eval "f=\$IMG_FILE_$i; h=\$IMG_SHA_$i; tgt=\$IMG_TARGET_$i; off=\$IMG_OFFSET_$i; mode=\$IMG_MODE_$i"
	file="$IMG/$f"
	log "write: $f -> $tgt mode=$mode offset=$off"
	if [ "$mode" = "file" ]; then
		mkdir -p "$ROOT$(dirname "$tgt")" 2>/dev/null
		cp "$file" "$ROOT$tgt" || { log "copy to $tgt FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
		log "placed $(basename "$file") at $tgt"
	elif [ "$mode" = "partition" ]; then
		# refuse to write a partition that the kernel already reported bad blocks in:
		# "mtd write" skips bad blocks, which would shift every later block.
		blocks=$(dmesg 2>/dev/null | grep -i 'bad' | grep -ioE '0x[0-9a-f]+|[0-9]+' | sort -u)
		idx=""
		for m in /sys/class/mtd/mtd[0-9]*; do
			[ "$(cat "$m/name" 2>/dev/null)" = "$tgt" ] && idx=${m##*/mtd}
		done
		size=$(cat /sys/class/mtd/mtd${idx}/size 2>/dev/null)
		[ -n "$size" ] || size=$(grep " \"$tgt\"" /proc/mtd 2>/dev/null | cut -d: -f2)
		if [ -n "$blocks" ] && [ -n "$size" ]; then
			for b in $blocks; do
				case "$b" in 0x*) v=$((b));; *) v=$b;; esac
				[ "$v" -gt 1 ] 2>/dev/null || continue
				if [ "$v" -lt "$size" ]; then
					log "ABORT: bad block $b inside $tgt ($size bytes); refusing to shift data"
					rm -f "$STATE/running"; touch "$STATE/badblock"
					exit 1
				fi
			done
		fi
		mtd write "$file" "$tgt" || { log "mtd write $tgt FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
		# read back what we just wrote; a skipped bad block shows up here
		rdev=/dev/mtdblock${idx}
		if [ -e "$rdev" ]; then
			want=$(sha256 "$file")
			n=$(wc -c < "$file")
			got=$(dd if="$rdev" bs=65536 2>/dev/null | head -c "$n" | sha256sum | cut -d' ' -f1)
			if [ "$got" != "$want" ]; then
				log "CRITICAL: readback mismatch on $tgt (want $want got $got); NOT rebooting"
				rm -f "$STATE/running"; touch "$STATE/readback-failed"
				exit 1
			fi
			log "readback ok for $tgt ($n bytes)"
		fi
	else
		# offset write inside one partition: erase the covering blocks, then nandwrite
		start=$((off / 131072))
		n=$(( ( $(wc -c < "$file") + 131071 ) / 131072 ))
		flash_erase "/dev/$tgt" "$start" "$n" || { log "flash_erase $tgt FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
		nandwrite -p -s "$off" "/dev/$tgt" "$file" || { log "nandwrite $tgt FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
	fi
	i=$((i + 1))
done

ENV_COUNT="__ENV_COUNT__"
if [ "$ENV_COUNT" -gt 0 ]; then
	j=0
	while [ "$j" -lt "$ENV_COUNT" ]; do
		eval "k=\$ENV_KEY_$j; v=\$ENV_VAL_$j"
		log "env: $k=$v"
		fw_setenv "$k" "$v" || log "fw_setenv $k FAILED"
		j=$((j + 1))
	done
fi

sync
log "all writes done"
echo "$RUN_ID" > "$STATE/done"
rm -f "$STATE/running"
if [ "$DO_REBOOT" = "1" ]; then
	log "rebooting into the new image"
	sleep 2
	reboot
fi
exit 0
"""


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


class Plan:
    """What the device is allowed to write.

    mode: "probe" (nothing but a marker) or "flash".
    entries: target partition name, offset inside it (0 = whole partition),
             mode "partition" (mtd write the whole partition) or "offset".
    """

    def __init__(self, mode="probe", entries=(), env=(), backup=False,
                 reboot=True, pc_ip="192.168.0.2", pc_port=52010, note=""):
        if mode not in ("probe", "flash"):
            raise ValueError("mode must be probe or flash")
        self.mode = mode
        self.entries = list(entries)
        self.env = list(env)
        self.backup = backup
        self.reboot = reboot
        self.pc_ip = pc_ip
        self.pc_port = pc_port
        self.note = note

    def check(self):
        if self.mode == "flash" and not self.entries:
            raise ValueError("flash mode needs at least one entry")
        for e in self.entries:
            for k in ("image", "target", "mode", "sha256"):
                if k not in e:
                    raise ValueError(f"entry missing {k}: {e}")
            if e["mode"] not in ("partition", "offset", "file"):
                raise ValueError("entry mode must be partition, offset or file")
            if e["mode"] == "file" and not str(e["target"]).startswith("/"):
                raise ValueError(f"file entry needs an absolute target path: {e['target']!r}")
            if e["mode"] == "offset":
                off = int(e.get("offset", 0))
                if off % 131072:
                    raise ValueError(f"offset {off} is not 128 KiB aligned")


def _render(plan: Plan) -> tuple[str, str]:
    img_lines, env_lines = [], []
    for i, e in enumerate(plan.entries):
        img_lines.append(f'IMG_FILE_{i}="{e["image"]}"')
        img_lines.append(f'IMG_SHA_{i}="{e["sha256"]}"')
        img_lines.append(f'IMG_TARGET_{i}="{e["target"]}"')
        img_lines.append(f'IMG_MODE_{i}="{e["mode"]}"')
        img_lines.append(f'IMG_OFFSET_{i}="{int(e.get("offset", 0))}"')
    for j, (k, v) in enumerate(plan.env):
        env_lines.append(f'ENV_KEY_{j}="{k}"')
        env_lines.append(f'ENV_VAL_{j}="{v}"')
    script = (RUNNER
              .replace("__PC_IP__", plan.pc_ip)
              .replace("__PC_PORT__", str(plan.pc_port))
              .replace("__MODE__", plan.mode).replace("__RUN_ID__", secrets.token_hex(8))
              .replace("__DO_BACKUP__", "1" if plan.backup else "0")
              .replace("__DO_REBOOT__", "1" if plan.reboot else "0")
              .replace("__IMAGE_COUNT__", str(len(plan.entries)))
              .replace("__ENV_COUNT__", str(len(plan.env))))
    return script, "\n".join(img_lines + env_lines) + "\n"


def build(plan: Plan, images, out_path: str) -> dict:
    """images: list of local file paths referenced by plan entries (by basename)."""
    plan.check()
    script, plan_sh = _render(plan)
    by_name = {os.path.basename(p): p for p in images}
    missing = [e["image"] for e in plan.entries if e["image"] not in by_name]
    if missing:
        raise ValueError(f"images not supplied: {missing}")

    meta = {
        "kind": "xrflash-bootstrap", "format": 1,
        "createdUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": plan.mode,
        "backup": plan.backup,
        "reboot": plan.reboot,
        "pc": f"{plan.pc_ip}:{plan.pc_port}",
        "note": plan.note,
        "entries": plan.entries,
        "env": [{"key": k, "value": v} for k, v in plan.env],
        "images": [{"name": n, "bytes": os.path.getsize(p), "sha256": _sha(p)}
                   for n, p in sorted(by_name.items())],
    }

    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    with tarfile.open(out_path, "w:gz", format=tarfile.GNU_FORMAT) as tar:
        def add_bytes(name, data: bytes, mode=0o644):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = mode
            ti.mtime = int(time.time())
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            tar.addfile(ti, io.BytesIO(data))

        def add_file(name, path, mode):
            ti = tar.gettarinfo(path, arcname=name)
            ti.mode = mode
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            with open(path, "rb") as f:
                tar.addfile(ti, f)

        add_bytes(f"{MARKER_DIR}/run.sh", script.encode(), 0o755)
        add_bytes(f"{MARKER_DIR}/plan.sh", plan_sh.encode(), 0o644)
        add_bytes(f"{MARKER_DIR}/manifest.json",
                  json.dumps(meta, indent=2).encode(), 0o644)
        add_bytes(INIT_PATH, INIT_SCRIPT.encode(), 0o755)
        for name, path in sorted(by_name.items()):
            add_file(f"{MARKER_DIR}/img/{name}", path, 0o644)

    return {"bundle": out_path, "bytes": os.path.getsize(out_path),
            "sha256": _sha(out_path), "mode": plan.mode,
            "images": meta["images"], "entries": plan.entries}


# --------------------------------------------------------------------------
# backup receiver (device -> PC), framing:  XB1 <name> <size> <sha256>\n + data
# --------------------------------------------------------------------------
def serve_backup(out_dir: str, host="0.0.0.0", port=52010, expect_ip=None,
                 timeout=1800.0, log=print) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(4)
    srv.settimeout(5.0)
    log(f"[backup] listening on {host}:{port} -> {out_dir}")
    parts, total = [], 0
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            try:
                conn, peer = srv.accept()
            except socket.timeout:
                continue
            with conn:
                if not _peer_allowed(peer[0], expect_ip):
                    log(f"[backup] ignoring {peer[0]}")
                    continue
                conn.settimeout(120.0)
                f = conn.makefile("rb")
                line = f.readline(256)
                if not line:
                    continue
                fields = line.decode("ascii", "replace").strip().split(" ")
                if len(fields) != 4 or fields[0] != "XB1":
                    log(f"[backup] bad header {line!r}")
                    continue
                _, name, size_s, digest = fields
                size = int(size_s)
                if name == "end":
                    log(f"[backup] device signalled end")
                    return {"dir": out_dir, "parts": parts, "bytes": total}
                path = os.path.join(out_dir, f"{name}.bin")
                h = hashlib.sha256()
                got = 0
                with open(path, "wb") as g:
                    while got < size:
                        chunk = f.read(min(1 << 20, size - got))
                        if not chunk:
                            raise IOError("truncated stream")
                        g.write(chunk)
                        h.update(chunk)
                        got += len(chunk)
                if h.hexdigest() != digest:
                    raise IOError(f"{name}: sha mismatch device={digest} local={h.hexdigest()}")
                parts.append({"name": name, "bytes": size, "sha256": digest, "file": path})
                total += size
                log(f"[backup] {name}: {size} bytes ok ({digest[:12]}...)")
    finally:
        srv.close()
    raise TimeoutError("backup stream did not complete")


def _peer_allowed(ip: str, expect) -> bool:
    if not expect:
        return True
    expect = [expect] if isinstance(expect, str) else list(expect)
    return any(ip == e or ip.startswith(e.rstrip("*")) for e in expect)


# ======================================================================
# netutil.py
# ======================================================================

"""Windows network helpers for the GUI (explicit, reversible, no silent changes)."""

import ipaddress
import json
import subprocess


def _run(args, run=subprocess.run):
    return run(args, capture_output=True, text=True, timeout=30,
               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def list_wired(run=subprocess.run):
    """Return [{name, ipv4:[...], up:bool}] for physical Ethernet adapters."""
    try:
        out = _run(["powershell", "-NoProfile", "-Command",
                    "Get-NetAdapter -Physical | Where-Object {$_.InterfaceDescription -notmatch "
                    "'Hyper-V|Virtual|WSL'} | Select-Object Name,Status,InterfaceDescription | "
                    "ConvertTo-Json -Compress"], run).stdout
        adapters = json.loads(out or "[]")
        if isinstance(adapters, dict):
            adapters = [adapters]
    except Exception:
        adapters = []
    res = []
    for a in adapters:
        name = a.get("Name", "")
        ips = []
        try:
            out = _run(["powershell", "-NoProfile", "-Command",
                        f"(Get-NetIPAddress -InterfaceAlias '{name}' -AddressFamily IPv4 "
                        f"-ErrorAction SilentlyContinue).IPAddress | ConvertTo-Json -Compress"], run).stdout
            v = json.loads(out or "[]")
            ips = [v] if isinstance(v, str) else list(v or [])
        except Exception:
            pass
        res.append({"name": name, "ipv4": ips,
                    "up": str(a.get("Status", "")).lower() == "up",
                    "desc": a.get("InterfaceDescription", "")})
    return res


def set_static(name: str, ip: str, prefix: int = 24, run=subprocess.run):
    ipaddress.IPv4Address(ip)
    args = ["netsh", "interface", "ip", "set", "address",
            f"name={name}", "static", ip, str(prefix)]
    r = _run(args, run)
    return {"ok": r.returncode == 0, "cmd": " ".join(args),
            "out": (r.stdout or "") + (r.stderr or "")}


def add_address(name: str, ip: str, prefix: int = 24, run=subprocess.run):
    ipaddress.IPv4Address(ip)
    args = ["netsh", "interface", "ip", "add", "address",
            f"name={name}", ip, f"255.255.255.{256 - (1 << (32 - prefix))}"]
    r = _run(args, run)
    return {"ok": r.returncode == 0, "cmd": " ".join(args),
            "out": (r.stdout or "") + (r.stderr or "")}


def reset_dhcp(name: str, run=subprocess.run):
    args = ["netsh", "interface", "ip", "set", "address", f"name={name}", "dhcp"]
    r = _run(args, run)
    return {"ok": r.returncode == 0, "cmd": " ".join(args),
            "out": (r.stdout or "") + (r.stderr or "")}


def has_ip(iface: dict, ip: str) -> bool:
    return any(str(x).split("/")[0] == ip for x in iface.get("ipv4", []))


def pick_for_subnet(ifaces, subnet: str):
    """Pick the first up adapter already carrying an address in `subnet` (e.g. 192.168.255.)."""
    for i in ifaces:
        if i.get("up") and any(str(x).startswith(subnet) for x in i.get("ipv4", [])):
            return i
    return None


# ======================================================================
# guimodel.py
# ======================================================================

"""Headless operations layer used by the GUI (and testable without a display)."""

import json
import os
import tempfile
import time






class Session:
    def __init__(self, log=lambda s: None):
        self.log = log
        self.host = "http://192.168.255.1"
        self.bind_ip = None
        self.client = None
        self.demo_httpd = None
        self.demo_store = None
        self.demo_dir = None

    # ---- connection ----
    def connect(self, host=None, bind_ip=None, timeout=30.0):
        self.host = (host or self.host).rstrip("/")
        self.bind_ip = bind_ip or None
        self.client = RecoveryClient(self.host, timeout=timeout, bind_ip=self.bind_ip,
                                     log=self.log)
        return self.probe()

    def probe(self):
        if not self.client:
            self.connect()
        d = self.client.probe()
        self.log(f"设备: {d.model} / {d.version} / {d.flash_bytes} bytes")
        return d

    def storage(self):
        if not self.client:
            self.connect()
        return self.client.storage()

    # ---- backup ----
    def backup(self, kind, name, offset, size, out_path, segment=1024 * 1024,
               on_progress=None):
        if not self.client:
            self.connect()
        res = self.client.backup(kind, name, offset, size, out_path, segment=segment,
                                 on_progress=on_progress)
        self.log(f"备份 {kind}:{name} -> {out_path} ({res['length']} B, {res['sha256'][:16]}…)")
        return res

    def identity(self, out_path, volume="factory", mtd="spi-nand0", offset=0x400000,
                 length=2 * 1024 * 1024):
        targets = self.storage()
        vol = [t for t in targets if t.kind == "ubi" and t.name == volume]
        if len(vol) == 1 and vol[0].size >= length:
            return self.backup("ubi", volume, 0, length, out_path)
        return self.backup("mtd", mtd, offset, length, out_path)

    def backup_all(self, layout_path, out_dir, on_progress=None):
        with open(layout_path, "r", encoding="utf-8") as f:
            lay = json.load(f)
        targets = {(t.kind, t.name): t for t in self.storage()}
        os.makedirs(out_dir, exist_ok=True)
        image = os.path.join(out_dir, "restore-fullflash.bin")
        tmp = image + ".partial"
        parts, h_full = [], __import__("hashlib").sha256()
        total = sum(p["length"] for p in lay["parts"]) or 1
        done = 0
        with open(tmp, "wb") as out:
            for p in sorted(lay["parts"], key=lambda x: x["offset"]):
                kind = p.get("kind", "mtd")
                name = p.get("name", p["role"])
                t = targets.get((kind, name))
                captured = False
                if t is not None and t.size >= p["length"]:
                    seg = os.path.join(out_dir, f".{p['role']}.bin")
                    self.backup(kind, name, p.get("source_offset", 0), p["length"], seg)
                    with open(seg, "rb") as f:
                        data = f.read()
                    os.remove(seg)
                    out.write(data)
                    h_full.update(data)
                    captured = True
                    digest = __import__("hashlib").sha256(data).hexdigest()
                else:
                    fill = bytes([lay.get("fill", 0xFF)]) * p["length"]
                    out.write(fill)
                    h_full.update(fill)
                    digest = __import__("hashlib").sha256(fill).hexdigest()
                done += p["length"]
                if on_progress:
                    on_progress(min(1.0, done / total), p["role"])
                parts.append({"role": p["role"], "offset": p["offset"],
                              "length": p["length"], "sha256": digest,
                              "captured": captured})
        os.replace(tmp, image)
        full = h_full.hexdigest()
        with open(os.path.join(out_dir, "SHA256.txt"), "w", encoding="utf-8") as f:
            f.write(f"{full}  restore-fullflash.bin\n")
        with open(os.path.join(out_dir, "backup-info.json"), "w", encoding="utf-8") as f:
            json.dump({"kind": "xrflash-backup", "format": 1,
                       "createdUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                       "image": "restore-fullflash.bin", "imageSha256": full,
                       "parts": parts}, f, indent=2)
        self.log(f"整片备份完成: {image} ({full[:16]}…)")
        return {"dir": out_dir, "image": image, "sha256": full}

    # ---- flash ----
    def flash(self, op, path, extra=None, on_progress=None):
        if not self.client:
            self.connect()
        t = self.client.flash_file(op, path, 1800.0, extra or {}, on_progress=on_progress)
        self.log(f"{op}: {(t.output or '')[:120]}")
        return t

    def write_raw(self, offset, path):
        if not self.client:
            self.connect()
        t = self.client.write_raw("spi-nand0", offset, path, 900.0)
        self.log(f"raw write @{offset:#x}: {(t.output or '')[:120]}")
        return t

    def restore(self, image, on_progress=None, allow_nonstandard=False):
        if not self.client:
            self.connect()
        r = self.client.restore_v2(image, 3600.0,
                                   allow_nonstandard_geometry=allow_nonstandard,
                                   on_progress=on_progress)
        self.log(f"整片恢复完成: {r['windows']} 个窗口")
        return r

    def reset(self):
        if self.client:
            self.client.reset()
            self.log("已发送重启")

    # ---- bootstrap (stock side, local only) ----
    def build_bundle(self, out_path, mode="probe", uboot=None, firmware=None,
                     backup=False, pc_ip="192.168.0.2", pc_port=52010,
                     env=(), plan_file=None):
        if plan_file:
            from .bootstrap_cli import load_plan_file
            plan, images = load_plan_file(plan_file)
        elif mode == "probe":
            plan, images = bootstrap.Plan(mode="probe", env=list(env), backup=backup,
                                          pc_ip=pc_ip, pc_port=pc_port), []
        elif mode == "vendor":
            if not uboot:
                raise ValueError("vendor 模式需要 U-Boot 文件")
            entries = [{"image": os.path.basename(uboot),
                        "target": "/opt/econet/tcboot.bin", "mode": "file",
                        "offset": 0, "sha256": _sha(uboot)}]
            plan = bootstrap.Plan(mode="flash", entries=entries,
                                  env=[("version", "0.1")] + list(env), backup=backup,
                                  pc_ip=pc_ip, pc_port=pc_port,
                                  note="stock init.d/bootloader writes mtd0 from this file")
            images = [uboot]
        elif mode == "uboot":
            if not uboot:
                raise ValueError("uboot 模式需要 U-Boot 文件")
            entries = [{"image": os.path.basename(uboot), "target": "bootloader",
                        "mode": "partition", "offset": 0, "sha256": _sha(uboot)}]
            images = [uboot]
            if firmware:
                entries.append({"image": os.path.basename(firmware), "target": "tclinux",
                                "mode": "partition", "offset": 0, "sha256": _sha(firmware)})
                images.append(firmware)
            plan = bootstrap.Plan(mode="flash", entries=entries, env=list(env),
                                  backup=backup, pc_ip=pc_ip, pc_port=pc_port)
        else:
            raise ValueError(f"未知模式 {mode}")
        res = bootstrap.build(plan, images, out_path)
        self.log(f"已生成 {out_path} ({res['bytes']} B, {res['sha256'][:16]}…)")
        return res

    def push_stock(self, bundle, password, host="192.168.0.1", pin=None, http=False,
                   port=443, reboot=True, source_ip=None):
        c = StockClient(host=host, port=port, tls=not http, source_ip=source_ip,
                        pin=pin, log=self.log)
        p = c.probe()
        self.log(f"原厂页面: HTTP {p['status']}, 证书 {p['fingerprint']}")
        sid = c.login(password)
        self.log(f"已登录 (Session-Id={sid[:8]}…)")
        up = c.upload_vendor_config(bundle)
        self.log(f"上传: HTTP {up['status']} {up['response'][:60]}")
        if reboot:
            try:
                self.log("重启: " + c.reboot())
            except StockError as e:
                self.log(f"重启未确认: {e}")
        return {"probe": p, "upload": up}


def _sha(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


# ======================================================================
# guiapp.py
# ======================================================================

#!/usr/bin/env python3
"""XG2010G 刷机工具箱（真机版）—— Tkinter 图形界面，全部本地运行。

页签：
  设备     连接刷机模式（http://192.168.255.1），网卡助手，查看型号/存储目录
  备份     分区/身份数据/整片备份，按原厂布局拼装 restore-fullflash.bin
  刷写     bl2 / fip / factory / fit / 裸写 / 整片恢复
  免拆引导  给仍在跑原厂系统的机器生成并上传 vendor-config 包（含 PC 端备份监听）

硬门禁：没有完成整片备份（spi-nand0 全片，或按布局拼装），写引导链/裸写/整片恢复
的按钮保持禁用。

启动： python -m xrflash.guiapp
"""

import hashlib
import json
import os
import queue
import sys
import threading
import time
import traceback
import tkinter as tk
from tkinter import BooleanVar, StringVar, Tk, filedialog, messagebox, ttk




APP_TITLE = "XG2010G 刷机工具箱"
HERE = os.path.dirname(os.path.abspath(__file__))
LAYOUT = os.path.join(os.path.dirname(HERE), "layouts", "xr2010g-stock.json")
CONFIG = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                      "xrflash", "gui.json")


def num(text, default=0):
    text = (text or "").strip()
    if not text:
        return default
    return int(text, 16) if text.lower().startswith("0x") else int(text, 10)


def human(n):
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


class App:
    def __init__(self, root: Tk):
        self.root = root
        self.s = Session(self.log)
        self.q: queue.Queue = queue.Queue()
        self.targets = []
        self.gate = {"level": "none", "path": "", "sha": ""}
        self.cfg = self._load_cfg()
        self._build()
        self.root.after(100, self._pump)
        self._refresh_nics()
        self.log("就绪。真机流程：接 LAN4 → 电脑设 192.168.255.2/24 → 连接 → 备份 → 刷写。")
        if self.cfg.get("host"):
            self.host.set(self.cfg["host"])

    # ------------------------------------------------------------------ config
    def _load_cfg(self):
        try:
            with open(CONFIG, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_cfg(self):
        try:
            os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
            self.cfg.update({"host": self.host.get(), "bind": self.bind.get()})
            with open(CONFIG, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, indent=2)
        except Exception:
            pass

    # ------------------------------------------------------------------ ui
    def _build(self):
        root = self.root
        root.title(APP_TITLE)
        root.geometry("1100x800")
        root.minsize(960, 700)
        st = ttk.Style(root)
        try:
            st.theme_use("vista")
        except tk.TclError:
            pass
        st.configure("H1.TLabel", font=("Microsoft YaHei UI", 15, "bold"))
        st.configure("Sub.TLabel", foreground="#555")
        st.configure("Warn.TLabel", foreground="#b00020")
        st.configure("Ok.TLabel", foreground="#0b7a0b")

        head = ttk.Frame(root, padding=(12, 10, 12, 2))
        head.pack(fill="x")
        ttk.Label(head, text="XG2010G 刷机工具箱", style="H1.TLabel").pack(side="left")
        ttk.Label(head, text="备份 / 刷写 / 整片恢复 / 免拆引导 · 全本地",
                  style="Sub.TLabel").pack(side="left", padx=12)
        self.status = ttk.Label(head, text="未连接", style="Warn.TLabel")
        self.status.pack(side="right")

        bar = ttk.Frame(root, padding=(12, 0, 12, 6))
        bar.pack(fill="x")
        ttk.Label(bar, text="设备地址").pack(side="left")
        self.host = StringVar(value="http://192.168.255.1")
        ttk.Entry(bar, textvariable=self.host, width=26).pack(side="left", padx=(4, 10))
        ttk.Label(bar, text="本机源地址").pack(side="left")
        self.bind = StringVar(value="")
        ttk.Entry(bar, textvariable=self.bind, width=15).pack(side="left", padx=(4, 10))
        ttk.Button(bar, text="连接并探测", command=self.do_connect).pack(side="left")
        ttk.Button(bar, text="刷新存储", command=self.do_storage).pack(side="left", padx=6)

        self.nb = ttk.Notebook(root)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        self._tab_device()
        self._tab_backup()
        self._tab_flash()
        self._tab_boot()

        logf = ttk.LabelFrame(root, text="运行日志", padding=6)
        logf.pack(fill="both", expand=False, padx=12, pady=(0, 6))
        self.logbox = tk.Text(logf, height=9, wrap="none", font=("Consolas", 9))
        sb = ttk.Scrollbar(logf, orient="vertical", command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        self.logbox.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        f = ttk.Frame(logf)
        f.pack(side="right", fill="y", padx=(6, 0))
        ttk.Button(f, text="清空", command=lambda: self.logbox.delete("1.0", "end")).pack(fill="x")
        ttk.Button(f, text="保存", command=self.save_log).pack(fill="x", pady=4)

        self.pb = ttk.Progressbar(root, mode="determinate", maximum=100)
        self.pb.pack(fill="x", padx=12, pady=(0, 10))
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _tab_device(self):
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text=" 设备 ")
        box = ttk.LabelFrame(f, text="设备信息", padding=10)
        box.pack(fill="x")
        self.dev = {}
        for i, (k, t) in enumerate((("model", "型号"), ("version", "引导版本"),
                                    ("flash", "容量"), ("ubi", "UBI"),
                                    ("restore", "整片恢复"), ("addr", "地址"))):
            ttk.Label(box, text=t).grid(row=i // 3, column=(i % 3) * 2, sticky="w",
                                        padx=(0, 6), pady=3)
            v = ttk.Label(box, text="—", style="Sub.TLabel")
            v.grid(row=i // 3, column=(i % 3) * 2 + 1, sticky="w", padx=(0, 26), pady=3)
            self.dev[k] = v

        nic = ttk.LabelFrame(f, text="网卡助手（可选；会修改电脑网络设置，可一键恢复 DHCP）", padding=10)
        nic.pack(fill="x", pady=10)
        self.nic = StringVar()
        self.nic_combo = ttk.Combobox(nic, textvariable=self.nic, width=46, state="readonly")
        self.nic_combo.grid(row=0, column=0, sticky="w")
        ttk.Button(nic, text="刷新", command=self._refresh_nics).grid(row=0, column=1, padx=6)
        ttk.Button(nic, text="设为 192.168.255.2/24（刷机模式）",
                   command=lambda: self._set_nic("192.168.255.2")).grid(row=1, column=0, sticky="w", pady=6)
        ttk.Button(nic, text="设为 192.168.0.2/24（原厂页面）",
                   command=lambda: self._set_nic("192.168.0.2")).grid(row=1, column=1, sticky="w", padx=6)
        ttk.Button(nic, text="恢复自动获取 DHCP", command=self._reset_nic).grid(row=1, column=2,
                                                                             sticky="w", padx=6)
        self.nic_state = ttk.Label(nic, text="", style="Sub.TLabel")
        self.nic_state.grid(row=2, column=0, columnspan=3, sticky="w")

        tvf = ttk.LabelFrame(f, text="存储目录（/api/storage）", padding=8)
        tvf.pack(fill="both", expand=True)
        self.tv = ttk.Treeview(tvf, columns=("kind", "name", "size", "whole"),
                               show="headings", height=12)
        for c, t, w in (("kind", "类型", 80), ("name", "名称", 240), ("size", "大小", 140),
                        ("whole", "整片", 70)):
            self.tv.heading(c, text=t)
            self.tv.column(c, width=w, anchor="w")
        self.tv.pack(fill="both", expand=True)

    def _tab_backup(self):
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text=" 备份 ")
        self.gate_lbl = ttk.Label(f, text="备份门禁：未通过 —— 请先做整片备份",
                                  style="Warn.TLabel")
        self.gate_lbl.pack(anchor="w", pady=(0, 6))

        r = ttk.LabelFrame(f, text="按分区备份（只读）", padding=10)
        r.pack(fill="x")
        ttk.Label(r, text="目标").grid(row=0, column=0, sticky="w")
        self.bk_target = StringVar()
        self.bk_combo = ttk.Combobox(r, textvariable=self.bk_target, width=36, state="readonly")
        self.bk_combo.grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(r, text="偏移").grid(row=0, column=2, sticky="w")
        self.bk_off = StringVar(value="0")
        ttk.Entry(r, textvariable=self.bk_off, width=12).grid(row=0, column=3, padx=6)
        ttk.Label(r, text="长度(0=整段)").grid(row=0, column=4, sticky="w")
        self.bk_size = StringVar(value="0")
        ttk.Entry(r, textvariable=self.bk_size, width=12).grid(row=0, column=5, padx=6)
        ttk.Label(r, text="保存为").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.bk_out = StringVar()
        ttk.Entry(r, textvariable=self.bk_out, width=64).grid(row=1, column=1, columnspan=4,
                                                              sticky="we", padx=6, pady=(8, 0))
        ttk.Button(r, text="选择…", command=lambda: self.pick_save(self.bk_out)).grid(
            row=1, column=5, pady=(8, 0))
        ttk.Button(r, text="开始备份", command=self.do_backup).grid(row=0, column=6, rowspan=2,
                                                                    padx=10, sticky="ns")

        q = ttk.LabelFrame(f, text="整机备份", padding=10)
        q.pack(fill="x", pady=10)
        ttk.Button(q, text="整片备份 spi-nand0（推荐，约 512 MiB）",
                   command=self.do_whole).pack(side="left")
        ttk.Button(q, text="按原厂布局拼装 restore-fullflash.bin",
                   command=self.do_backup_all).pack(side="left", padx=8)
        ttk.Button(q, text="只备份身份数据（2 MiB）",
                   command=self.do_identity).pack(side="left")
        ttk.Label(f, text="备份走设备的「下载租约」协议，逐段校验长度与 SHA-256；任何一段不完整都会整份作废。\n"
                          "整片备份完成后才会解锁「刷写」页里的引导链/裸写/整片恢复。",
                  style="Sub.TLabel", justify="left").pack(anchor="w", pady=8)

    def _tab_flash(self):
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text=" 刷写 ")
        box = ttk.LabelFrame(f, text="写入分区", padding=10)
        box.pack(fill="x")
        self.files = {}
        rows = (("flash-bl2", "BL2 / 预加载器", "mtd bl2", True),
                ("flash-uboot", "U-Boot FIP", "UBI 卷 fip", True),
                ("flash-board-data", "身份数据 factory", "UBI 卷 factory", False),
                ("flash", "系统固件 (*.itb)", "UBI 卷 fit", False))
        self.btns = {}
        for i, (op, label, where, gated) in enumerate(rows):
            ttk.Label(box, text=label).grid(row=i, column=0, sticky="w", pady=3)
            v = StringVar()
            self.files[op] = v
            ttk.Entry(box, textvariable=v, width=68).grid(row=i, column=1, sticky="we", padx=6)
            ttk.Button(box, text="选择…", command=lambda v=v: self.pick_open(v)).grid(row=i, column=2)
            b = ttk.Button(box, text="写入", command=lambda op=op: self.do_flash(op))
            b.grid(row=i, column=3, padx=6)
            ttk.Label(box, text=where, style="Sub.TLabel").grid(row=i, column=4, sticky="w")
            if gated:
                self.btns[op] = b
        box.columnconfigure(1, weight=1)

        adv = ttk.LabelFrame(f, text="高级（需要整片备份门禁）", padding=10)
        adv.pack(fill="x", pady=10)
        ttk.Label(adv, text="裸写偏移").grid(row=1, column=0, sticky="w", pady=4)
        self.raw_off = StringVar(value="0x0")
        ttk.Entry(adv, textvariable=self.raw_off, width=14).grid(row=1, column=1, sticky="w")
        self.raw_file = StringVar()
        ttk.Entry(adv, textvariable=self.raw_file, width=50).grid(row=1, column=2, padx=6, sticky="we")
        ttk.Button(adv, text="选择…", command=lambda: self.pick_open(self.raw_file)).grid(row=1, column=3)
        self.btn_raw = ttk.Button(adv, text="裸写（128 KiB 对齐）", command=self.do_raw)
        self.btn_raw.grid(row=1, column=4, padx=6)
        ttk.Label(adv, text="恢复镜像").grid(row=2, column=0, sticky="w", pady=4)
        self.rst_file = StringVar()
        ttk.Entry(adv, textvariable=self.rst_file, width=50).grid(row=2, column=2, padx=6, sticky="we")
        ttk.Button(adv, text="选择…", command=lambda: self.pick_open(self.rst_file)).grid(row=2, column=3)
        self.btn_restore = ttk.Button(adv, text="整片恢复", command=self.do_restore)
        self.btn_restore.grid(row=2, column=4, padx=6)
        adv.columnconfigure(2, weight=1)
        ttk.Label(f, text="每次写入都会检查设备回执；出现「Skipping bad block」立即中止，失败不重试。",
                  style="Sub.TLabel").pack(anchor="w")
        self._apply_gate()

    def _tab_boot(self):
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text=" 免拆引导 ")
        ttk.Label(f, text="把用户自己的 U-Boot 交给原厂自更新（需要设备仍运行原厂固件；生成包可离线）",
                  style="Sub.TLabel").pack(anchor="w")
        box = ttk.LabelFrame(f, text="① 生成 vendor-config 压缩包", padding=10)
        box.pack(fill="x", pady=8)
        self.plan = StringVar(value="probe")
        for i, (v, t) in enumerate((
                ("probe", "探针（只写一个 txt，不碰 flash —— 先做这一步）"),
                ("vendor", "引导替换：放 /opt/econet/tcboot.bin + version=0.1，原厂 init 擦写 mtd0"),
                ("uboot", "直接 mtd write bootloader 分区（进阶）"))):
            ttk.Radiobutton(box, text=t, value=v, variable=self.plan).grid(
                row=i, column=0, columnspan=3, sticky="w")
        ttk.Label(box, text="U-Boot").grid(row=3, column=0, sticky="w", pady=3)
        self.bo_uboot = StringVar()
        ttk.Entry(box, textvariable=self.bo_uboot, width=62).grid(row=3, column=1, sticky="we", padx=6)
        ttk.Button(box, text="选择…", command=lambda: self.pick_open(self.bo_uboot)).grid(row=3, column=2)
        ttk.Label(box, text="固件(可选)").grid(row=4, column=0, sticky="w")
        self.bo_fw = StringVar()
        ttk.Entry(box, textvariable=self.bo_fw, width=62).grid(row=4, column=1, sticky="we", padx=6)
        ttk.Button(box, text="选择…", command=lambda: self.pick_open(self.bo_fw)).grid(row=4, column=2)
        ttk.Label(box, text="电脑 IP").grid(row=5, column=0, sticky="w", pady=3)
        self.bo_pc = StringVar(value="192.168.0.2")
        ttk.Entry(box, textvariable=self.bo_pc, width=16).grid(row=5, column=1, sticky="w", padx=6)
        ttk.Label(box, text="env").grid(row=5, column=2, sticky="e")
        self.bo_env = StringVar()
        ttk.Entry(box, textvariable=self.bo_env, width=26).grid(row=5, column=3, sticky="w")
        self.bo_backup = BooleanVar(value=True)
        ttk.Checkbutton(box, text="上传前先整片备份到本机（强烈建议）",
                        variable=self.bo_backup).grid(row=6, column=0, columnspan=2, sticky="w")
        ttk.Button(box, text="生成压缩包…", command=self.do_build).grid(row=7, column=0,
                                                                       columnspan=2, pady=8, sticky="w")
        box.columnconfigure(1, weight=1)

        up = ttk.LabelFrame(f, text="② 上传到原厂系统", padding=10)
        up.pack(fill="x")
        ttk.Label(up, text="原厂地址").grid(row=0, column=0, sticky="w")
        self.st_host = StringVar(value="192.168.0.1")
        ttk.Entry(up, textvariable=self.st_host, width=16).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(up, text="Admin Password").grid(row=0, column=2, sticky="w")
        self.st_pwd = StringVar()
        ttk.Entry(up, textvariable=self.st_pwd, width=20, show="*").grid(row=0, column=3, padx=6)
        ttk.Label(up, text="证书指纹(可空)").grid(row=0, column=4, sticky="w")
        self.st_pin = StringVar()
        ttk.Entry(up, textvariable=self.st_pin, width=26).grid(row=0, column=5, padx=6)
        ttk.Label(up, text="压缩包").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.bo_bundle = StringVar()
        ttk.Entry(up, textvariable=self.bo_bundle, width=60).grid(row=1, column=1, columnspan=4,
                                                                  sticky="we", padx=6, pady=(8, 0))
        ttk.Button(up, text="选择…", command=lambda: self.pick_open(self.bo_bundle)).grid(
            row=1, column=5, pady=(8, 0))
        ttk.Button(up, text="上传并重启", command=self.do_push).grid(row=0, column=6, rowspan=2,
                                                                     padx=10, sticky="ns")
        self.bo_bkdir = StringVar()
        ttk.Label(up, text="备份目录").grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(up, textvariable=self.bo_bkdir, width=60).grid(row=2, column=1, columnspan=4,
                                                                 sticky="we", padx=6, pady=(8, 0))
        ttk.Button(up, text="选择…", command=lambda: self.bo_bkdir.set(
            filedialog.askdirectory() or self.bo_bkdir.get())).grid(row=2, column=5, pady=(8, 0))
        ttk.Label(f, text="工具只投递文件；mtd0 的擦写由原厂 /etc/init.d/bootloader 在下次启动完成。\n"
                          "只对自己拥有的设备使用。",
                  style="Warn.TLabel", justify="left").pack(anchor="w", pady=8)

    # ------------------------------------------------------------------ infra
    def log(self, msg):
        self.q.put(("log", f"[{time.strftime('%H:%M:%S')}] {msg}\n"))

    def bg(self, label, fn, on_ok=None):
        def work():
            try:
                r = fn()
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                self.q.put(("err", label, e))
            else:
                self.q.put(("ok", r, on_ok))
            finally:
                self.q.put(("done",))
        threading.Thread(target=work, daemon=True).start()

    def _pump(self):
        try:
            while True:
                kind, *rest = self.q.get_nowait()
                if kind == "log":
                    self.logbox.insert("end", rest[0])
                    self.logbox.see("end")
                elif kind == "progress":
                    self.pb["value"] = max(0.0, min(100.0, rest[0] * 100))
                elif kind == "status":
                    self.status.configure(text=rest[0], style="Ok.TLabel" if rest[1] else "Warn.TLabel")
                elif kind == "ok":
                    r, cb = rest
                    if cb:
                        cb(r)
                elif kind == "err":
                    label, exc = rest
                    self.log(f"{label} 失败：{exc}")
                    messagebox.showerror(APP_TITLE, f"{label} 失败：\n{exc}")
                elif kind == "done":
                    self.pb["value"] = 0
        except queue.Empty:
            pass
        self.root.after(100, self._pump)

    def prog(self, frac):
        self.q.put(("progress", frac))

    def set_status(self, text, ok):
        self.q.put(("status", text, ok))

    def pick_open(self, var):
        p = filedialog.askopenfilename()
        if p:
            var.set(p)

    def pick_save(self, var):
        p = filedialog.asksaveasfilename()
        if p:
            var.set(p)

    def save_log(self):
        p = filedialog.asksaveasfilename(defaultextension=".txt")
        if p:
            with open(p, "w", encoding="utf-8") as f:
                f.write(self.logbox.get("1.0", "end"))
            self.log(f"日志已保存：{p}")

    def on_close(self):
        self._save_cfg()
        self.root.destroy()

    # ------------------------------------------------------------------ gate
    def _gate_pass(self, level, path, sha):
        self.gate = {"level": level, "path": path, "sha": sha}
        self._apply_gate()

    def _apply_gate(self):
        ok = self.gate["level"] == "whole" and os.path.isfile(self.gate["path"])
        style = "Ok.TLabel" if ok else "Warn.TLabel"
        text = (f"备份门禁：已通过（{os.path.basename(self.gate['path'])}, "
                f"{self.gate['sha'][:12]}…）" if ok else
                "备份门禁：未通过 —— 请先做整片备份（spi-nand0 或按布局拼装）")
        try:
            self.gate_lbl.configure(text=text, style=style)
        except AttributeError:
            return
        for b in getattr(self, "btns", {}).values():
            b.configure(state="normal" if ok else "disabled")
        for name in ("btn_raw", "btn_restore"):
            b = getattr(self, name, None)
            if b is not None:
                b.configure(state="normal" if ok else "disabled")

    def _require_gate(self):
        if self.gate["level"] != "whole" or not os.path.isfile(self.gate["path"]):
            messagebox.showwarning(APP_TITLE, "请先在「备份」页完成整片备份。\n"
                                              "没有完整备份不允许写引导链/裸写/整片恢复。")
            return False
        # cheap integrity check before a destructive step
        if os.path.getsize(self.gate["path"]) <= 0:
            messagebox.showwarning(APP_TITLE, "备份文件为空，请重新备份")
            return False
        return True

    # ------------------------------------------------------------------ device
    def do_connect(self):
        host = self.host.get().strip()
        bind = self.bind.get().strip() or None

        def work():
            d = self.s.connect(host, bind)
            return d, self.s.storage()

        def done(res):
            d, tg = res
            self.targets = tg
            self.set_status(f"已连接 {d.model}", True)
            self.dev["model"].configure(text=d.model)
            self.dev["version"].configure(text=d.version)
            self.dev["flash"].configure(text=human(d.flash_bytes))
            self.dev["ubi"].configure(text="是" if d.ubi else "否")
            r = d.xr_restore or {}
            self.dev["restore"].configure(text=(f"v{r.get('version')} "
                                               f"{'启用' if r.get('enabled') else '禁用'}")
                                          if r else "不支持")
            self.dev["addr"].configure(text=host)
            self._fill_targets(tg)

        self.bg("连接", work, done)

    def _fill_targets(self, tg):
        self.tv.delete(*self.tv.get_children())
        for t in tg:
            self.tv.insert("", "end", values=(t.kind, t.name, human(t.size),
                                              "是" if t.whole else ""))
        self.bk_combo["values"] = [f"{t.kind}:{t.name}" for t in tg]
        whole = [t for t in tg if t.whole]
        if whole:
            self.bk_target.set(f"{whole[0].kind}:{whole[0].name}")
        elif tg:
            self.bk_target.set(f"{tg[0].kind}:{tg[0].name}")

    def do_storage(self):
        self.bg("刷新存储", self.s.storage,
                lambda tg: (setattr(self, "targets", tg), self._fill_targets(tg)))

    # ------------------------------------------------------------------ nic
    def _refresh_nics(self):
        try:
            nics = netutil.list_wired()
        except Exception as e:  # noqa: BLE001
            self.log(f"枚举网卡失败：{e}")
            return
        self._nics = nics
        self.nic_combo["values"] = [f"{n['name']}  {'(已连接)' if n['up'] else '(未连接)'}  "
                                    f"{','.join(n['ipv4']) or '-'}" for n in nics]
        if nics and not self.nic.get():
            self.nic_combo.current(0)

    def _selected_nic(self):
        idx = self.nic_combo.current()
        if idx < 0 or idx >= len(getattr(self, "_nics", [])):
            messagebox.showwarning(APP_TITLE, "先选择一个有线网卡")
            return None
        return self._nics[idx]

    def _set_nic(self, ip):
        n = self._selected_nic()
        if not n:
            return
        if not messagebox.askyesno(APP_TITLE, f"将把「{n['name']}」设为 {ip}/24。\n"
                                              f"这会影响这台电脑的网络，之后可以点「恢复 DHCP」。继续？"):
            return
        r = netutil.set_static(n["name"], ip, 24)
        self.log(r["cmd"] + ("  ok" if r["ok"] else "  失败"))
        if r["out"].strip():
            self.log(r["out"].strip()[:300])
        self.nic_state.configure(text=f"{n['name']} -> {ip}/24" if r["ok"] else "设置失败，见日志")
        self._refresh_nics()

    def _reset_nic(self):
        n = self._selected_nic()
        if not n:
            return
        if not messagebox.askyesno(APP_TITLE, f"把「{n['name']}」恢复为自动获取 (DHCP)？"):
            return
        r = netutil.reset_dhcp(n["name"])
        self.log(r["cmd"] + ("  ok" if r["ok"] else "  失败"))
        self.nic_state.configure(text=f"{n['name']} -> DHCP")
        self._refresh_nics()

    # ------------------------------------------------------------------ backup
    def _target(self):
        v = self.bk_target.get()
        if ":" not in v:
            raise ValueError("先选择一个备份目标")
        k, n = v.split(":", 1)
        return k, n

    def do_backup(self):
        out = self.bk_out.get().strip() or filedialog.asksaveasfilename()
        if not out:
            return
        kind, name = self._target()
        off, size = num(self.bk_off.get()), num(self.bk_size.get())
        whole = kind == "mtd" and name == "spi-nand0" and off == 0 and size == 0

        def work():
            r = self.s.backup(kind, name, off, size, out,
                              on_progress=lambda p, t: self.prog(p / max(t, 1)))
            r["sha256"] = sha256_file(out)
            return r

        def done(r):
            if whole:
                self._gate_pass("whole", out, r["sha256"])
            messagebox.showinfo(APP_TITLE, f"备份完成\n{r['length']} 字节\n{r['sha256']}\n\n{out}")

        self.bg("备份", work, done)

    def do_identity(self):
        out = filedialog.asksaveasfilename(defaultextension=".bin", initialfile="dsd.bin")
        if not out:
            return
        self.bg("身份数据备份", lambda: self.s.identity(out),
                lambda r: messagebox.showinfo(APP_TITLE, f"已保存\n{r['sha256']}\n{out}"))

    def do_whole(self):
        d = filedialog.askdirectory(title="选择整片备份保存目录")
        if not d:
            return
        out = os.path.join(d, f"full-{time.strftime('%Y%m%d-%H%M%S')}.bin")

        def work():
            r = self.s.backup("mtd", "spi-nand0", 0, 0, out,
                              on_progress=lambda p, t: self.prog(p / max(t, 1)))
            r["sha256"] = sha256_file(out)
            return r

        def done(r):
            self._gate_pass("whole", out, r["sha256"])
            messagebox.showinfo(APP_TITLE, f"整片备份完成（门禁已解锁）\n{r['sha256']}\n{out}")

        self.bg("整片备份", work, done)

    def do_backup_all(self):
        d = filedialog.askdirectory(title="选择备份输出目录")
        if not d:
            return

        def work():
            r = self.s.backup_all(LAYOUT, d, on_progress=lambda f, role: self.prog(f))
            r["sha256"] = sha256_file(r["image"])
            return r

        def done(r):
            self._gate_pass("whole", r["image"], r["sha256"])
            messagebox.showinfo(APP_TITLE, f"拼装完成（门禁已解锁）\n{r['sha256']}\n{r['image']}")

        self.bg("按布局整片拼装", work, done)

    # ------------------------------------------------------------------ flash
    def _confirm(self, text):
        return messagebox.askyesno(APP_TITLE, text + "\n\n确认继续？", icon="warning")

    def do_flash(self, op):
        path = self.files[op].get().strip()
        if not path or not os.path.isfile(path):
            messagebox.showwarning(APP_TITLE, "先选择文件")
            return
        gated = op in ("flash-bl2", "flash-uboot")
        if gated and not self._require_gate():
            return
        if not self._confirm(f"将执行 {op}\n文件：{path}"):
            return
        extra = {"target": "factory"} if op == "flash-board-data" else None

        def work():
            t = self.s.flash(op, path, extra,
                             on_progress=lambda p, n: self.prog(p / max(n, 1)))
            return t.output or ""

        self.bg(op, work, lambda out: messagebox.showinfo(APP_TITLE, "设备回执：\n" + out[:400]))

    def do_raw(self):
        if not self._require_gate():
            return
        path, off = self.raw_file.get().strip(), num(self.raw_off.get())
        if not path or not os.path.isfile(path):
            messagebox.showwarning(APP_TITLE, "先选择要裸写的文件")
            return
        if not self._confirm(f"裸写 {path}\n偏移 {off:#x}（必须 128 KiB 对齐）"):
            return
        self.bg("裸写", lambda: self.s.write_raw(off, path),
                lambda t: messagebox.showinfo(APP_TITLE, (t.output or "")[:400]))

    def do_restore(self):
        if not self._require_gate():
            return
        path = self.rst_file.get().strip()
        if not path or not os.path.isfile(path):
            messagebox.showwarning(APP_TITLE, "先选择恢复镜像")
            return
        if not self._confirm(f"整片恢复会覆盖全部 flash：\n{path}"):
            return
        self.bg("整片恢复",
                lambda: self.s.restore(path, on_progress=lambda p, t: self.prog(p / max(t, 1))),
                lambda r: messagebox.showinfo(APP_TITLE, f"完成，{r['windows']} 个窗口已双哈希校验"))

    # ------------------------------------------------------------------ boot
    def do_build(self):
        plan = self.plan.get()
        out = filedialog.asksaveasfilename(defaultextension=".tar.gz",
                                           initialfile=f"{plan}-{time.strftime('%Y%m%d-%H%M')}.tar.gz")
        if not out:
            return
        uboot = self.bo_uboot.get().strip() or None
        fw = self.bo_fw.get().strip() or None
        env = []
        for item in (self.bo_env.get() or "").split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                env.append((k.strip(), v.strip()))

        def work():
            return self.s.build_bundle(out, mode=plan, uboot=uboot, firmware=fw,
                                       backup=self.bo_backup.get(), pc_ip=self.bo_pc.get(),
                                       env=env)

        self.bg("生成压缩包", work, lambda r: (self.bo_bundle.set(r["bundle"]),
                                              messagebox.showinfo(APP_TITLE,
                                                                  f"已生成\n{r['bundle']}\n"
                                                                  f"{r['bytes']} 字节\n{r['sha256']}")))

    def do_push(self):
        bundle = self.bo_bundle.get().strip()
        pwd = self.st_pwd.get()
        if not bundle or not os.path.isfile(bundle):
            messagebox.showwarning(APP_TITLE, "先选择压缩包")
            return
        if not pwd:
            messagebox.showwarning(APP_TITLE, "请输入机身标签上的 Admin Password")
            return
        bkdir = self.bo_bkdir.get().strip()
        want_backup = self.bo_backup.get()
        if want_backup and not bkdir:
            messagebox.showwarning(APP_TITLE, "勾选了先备份，请选择本机备份目录")
            return
        if not self._confirm("将登录原厂页面并上传该压缩包，设备随后会重启。\n"
                             "请确认这是你自己的设备。"):
            return
        pin = self.st_pin.get().strip() or None
        host = self.st_host.get().strip()

        def work():
            box = {}
            th = None
            if want_backup:
                def listen():
                    try:
                        box["r"] = bootstrap.serve_backup(
                            bkdir, port=52010, expect_ip=host, timeout=1800.0,
                            log=lambda s: self.log(s))
                    except Exception as e:  # noqa: BLE001
                        box["e"] = str(e)
                th = threading.Thread(target=listen, daemon=True)
                th.start()
                time.sleep(0.5)
            res = self.s.push_stock(bundle, pwd, host=host, pin=pin)
            if th:
                self.log("等待设备回传整片备份…")
                th.join(timeout=1800.0)
                if "e" in box:
                    res["backup_error"] = box["e"]
                else:
                    res["backup"] = box.get("r")
            return res

        def done(r):
            lines = [f"上传 HTTP {r['upload']['status']}：{r['upload']['response'][:60]}"]
            if r.get("backup"):
                b = r["backup"]
                lines.append(f"备份完成：{len(b['parts'])} 个分区，{human(b['bytes'])}，目录 {b['dir']}")
            elif r.get("backup_error"):
                lines.append(f"备份未完成：{r['backup_error']}")
            messagebox.showinfo(APP_TITLE, "\n".join(lines))

        self.bg("上传到原厂设备", work, done)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="XG2010G 刷机工具箱（真机版）")
    ap.add_argument("--geometry", default="1100x800")
    a = ap.parse_args(argv)
    root = Tk()
    root.geometry(a.geometry)
    App(root)
    root.mainloop()
    return 0


    sys.exit(main())


# =====================================================================
# 入口 / 自检
# =====================================================================
def _selftest():
    """Allocate a fake flash-mode device in-process and drive the client through it."""
    import tempfile, threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    FLASH = 512 * 1024 * 1024
    VOLS = {"fip": (0x01000000, 2 * 1024 * 1024), "factory": (0x03000000, 2 * 1024 * 1024),
            "fit": (0x04000000, 200 * 1024 * 1024)}
    MTD = {"bl2": (0, 128 * 1024), "ubi": (0x20000, FLASH - 0x20000)}
    tmp = tempfile.mkdtemp(prefix="xrflash-selftest-")
    path = os.path.join(tmp, "flash.bin")
    with open(path, "wb") as f:
        f.truncate(FLASH)
    st = {"upload_id": 0, "task_id": 0, "state": "idle", "busy": False, "code": 0,
          "output": "", "phase": "", "download_id": 0, "download_size": 0,
          "lease": None, "file": None}
    lock = threading.RLock()

    def rd(off, n):
        with open(path, "rb") as f:
            f.seek(off); return f.read(n)

    def wr(off, data):
        with open(path, "r+b") as f:
            f.seek(off); f.write(data)

    def snap():
        return {"upload_id": st["upload_id"], "state": st["state"], "busy": st["busy"],
                "code": st["code"], "output": st["output"], "id": st["task_id"],
                "phase": st["phase"], "download_id": st["download_id"],
                "download_size": st["download_size"]}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def js(self, o, c=200):
            b = json.dumps(o).encode()
            self.send_response(c); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b))); self.end_headers()
            self.wfile.write(b)
        def empty(self, c):
            self.send_response(c); self.send_header("Content-Length", "0"); self.end_headers()
        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/api/device":
                return self.js({"model": "Gemtek XG2010G", "version": "U-Boot 2026.07-wiro-selftest",
                                "ubi": True, "rebuild": False, "flash_bytes": FLASH})
            if p == "/api/storage":
                t = [{"kind": "mtd", "name": "spi-nand0", "size": FLASH, "whole": True}]
                t += [{"kind": "mtd", "name": n, "size": s} for n, (o, s) in MTD.items()]
                t += [{"kind": "ubi", "name": n, "size": s} for n, (o, s) in VOLS.items()]
                return self.js({"targets": t})
            if p == "/api/task":
                return self.js(snap())
            m = re.fullmatch(r"/api/download/(\d+)/(\d+)/(\d+)", p)
            if m:
                tid, off, n = (int(x) for x in m.groups())
                with lock:
                    if st["download_id"] != tid or not st["lease"]:
                        return self.empty(409)
                    base, total, served = st["lease"]
                    if served != off:
                        return self.empty(409)
                    data = rd(base + off, n)
                    st["lease"] = (base, total, off + n)
                    if off + n >= total:
                        st["busy"] = False; st["download_id"] = 0; st["lease"] = None
                        st["state"] = "done"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data))); self.end_headers()
                self.wfile.write(data)
                return
            return self.empty(404)
        def do_POST(self):
            p = self.path.split("?")[0]
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n)
            with lock:
                if p == "/api/upload":
                    st["upload_id"] += 1
                    fp = os.path.join(tmp, "upload.bin")
                    with open(fp, "wb") as f: f.write(body)
                    st["file"] = fp; st["state"] = "idle"; st["phase"] = "ready"
                    st["busy"] = False; st["code"] = 0
                    return self.js(snap())
                if p == "/api/task":
                    o = json.loads(body.decode() or "{}")
                    op = o.get("operation")
                    st["task_id"] += 1; st["code"] = 0; st["state"] = "done"
                    st["busy"] = False; st["phase"] = ""
                    if op == "backup":
                        kind, name = o.get("kind"), o.get("target")
                        off = int(o.get("offset", 0)); size = int(o.get("size", 0))
                        if kind == "mtd" and name == "spi-nand0":
                            base, total = off, size or (FLASH - off)
                        elif kind in ("mtd", "ubi") and name in VOLS:
                            base, total = VOLS[name][0] + off, size or VOLS[name][1]
                        elif kind == "mtd" and name in MTD:
                            base, total = MTD[name][0] + off, size or MTD[name][1]
                        else:
                            st["code"] = 2; st["state"] = "error"; return self.js(snap())
                        st["state"] = "done"; st["busy"] = True; st["phase"] = "backup-ready"
                        st["download_id"] = st["task_id"]; st["download_size"] = total
                        st["lease"] = (base, total, 0)
                        return self.js(snap())
                    data = b""
                    if st["file"] and os.path.exists(st["file"]):
                        data = open(st["file"], "rb").read()
                    if op == "flash-bl2":
                        wr(0, data); st["output"] = "BL2 written and verified"
                    elif op == "flash-uboot":
                        wr(VOLS["fip"][0], data)
                        st["output"] = f"FIP written and verified ({len(data)} bytes)"
                    elif op == "flash-board-data":
                        wr(VOLS["factory"][0], data)
                        st["output"] = f"Wrote and verified {len(data)} bytes in UBI volume 'factory'"
                    elif op == "flash":
                        wr(VOLS["fit"][0], data)
                        crc = zlib.crc32(rd(VOLS["fit"][0], len(data))) & 0xFFFFFFFF
                        st["output"] = f"Firmware written to UBI volume 'fit'; readback CRC {crc:08x}"
                    elif op == "ubi-rebuild":
                        st["output"] = "UBI rebuilt with empty base volumes"
                    elif op == "reset":
                        st["state"] = "idle"; st["output"] = "resetting"
                    else:
                        st["code"] = 2; st["state"] = "error"; st["output"] = "unknown op"
                    return self.js(snap())
            return self.empty(404)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    fails = []

    def chk(cond, what):
        print(("  ok   " if cond else "  FAIL ") + what)
        if not cond:
            fails.append(what)

    try:
        s = Session(log=lambda m: None)
        d = s.connect(url)
        chk(d.model == "Gemtek XG2010G" and d.flash_bytes == FLASH, "probe 型号/容量")
        chk(len(s.storage()) >= 5, "storage 目录")
        pre = os.path.join(tmp, "pre.bin")
        open(pre, "wb").write(os.urandom(128 * 1024))
        t = s.flash("flash-bl2", pre)
        chk("BL2 written and verified" in (t.output or ""), "写入 BL2 回执")
        fw = os.path.join(tmp, "fw.itb")
        open(fw, "wb").write(b"\xd00dfeed" + os.urandom(1024 * 1024))
        t = s.flash("flash", fw, on_progress=lambda p, n: None)
        chk("readback CRC" in (t.output or ""), "写入固件回执")
        out = os.path.join(tmp, "bk.bin")
        r = s.backup("ubi", "factory", 0, 0, out)
        chk(r["sha256"] == hashlib.sha256(open(out, "rb").read()).hexdigest(), "备份 SHA-256")
    finally:
        httpd.shutdown()
    print(f"\n自检：{len(fails)} 项失败" if fails else "\n自检通过（0 失败）")
    return 1 if fails else 0


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="XG2010G_Toolkit", description="XG2010G 刷机工具箱（单文件）")
    ap.add_argument("--selftest", action="store_true", help="内置自检，不需要硬件")
    ap.add_argument("--geometry", default="1100x800")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    root = Tk()
    root.geometry(a.geometry)
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
