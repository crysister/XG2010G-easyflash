"""xrflash.mock -- a fake "flash mode" bootloader for offline testing.

Implements the same JSON REST contract as the observed device (task states,
download leases, readback receipts, xr_restore v2 physical windows) so the
client, CLI and a future U-Boot port can be exercised with no hardware.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

K = 1024
M = 1024 * 1024
ERASE = 128 * K
ZERO64 = "0" * 64


class Store:
    def __init__(self, path: str, flash_bytes: int = 512 * M, bad_blocks=(),
                 fail_ops=(), restore_adv=None, volumes=None):
        self.path = path
        self.lock = threading.RLock()
        self.flash_bytes = flash_bytes
        self.bad_blocks = set(bad_blocks)
        self.fail_ops = set(fail_ops)
        self.mtd = {"bl2": (0x0, 128 * K), "ubi": (0x20000, flash_bytes - 0x20000)}
        self.volumes = volumes or self._default_volumes()
        self.restore_adv = restore_adv
        # task state
        self.upload_id = 0
        self.task_id = 0
        self.upload_path = None
        self.state = "idle"
        self.busy = False
        self.code = 0
        self.output = ""
        self.phase = ""
        self.download_id = 0
        self.download_size = 0
        self.lease = None
        # physical (xr_restore v2) state
        self.phys = {"session": 0, "state": 0, "offset": 0, "length": 0,
                     "next_offset": 0, "boot_done": 0,
                     "sha256": ZERO64, "readback_sha256": ZERO64}
        self.rebuilt = False
        if not os.path.exists(path):
            with open(path, "wb") as f:
                f.truncate(flash_bytes)

    def _default_volumes(self):
        small = self.flash_bytes <= 8 * M
        sizes = {
            "fip": 512 * K if small else 2 * M,
            "ubootenv": 64 * K if small else 128 * K,
            "ubootenv2": 64 * K if small else 128 * K,
            "factory": 256 * K if small else 2 * M,
        }
        vols = {}
        off = 0x100000
        for name, size in sizes.items():
            vols[name] = (off, size)
            off += size
        fit_off = (off + 0xffff) & ~0xffff
        fit_size = self.flash_bytes - fit_off - 64 * K
        if fit_size <= 0:
            raise ValueError("flash too small for the mock volume layout")
        vols["fit"] = (fit_off, fit_size)
        return vols

    # ---- raw helpers ----
    def read(self, off, n):
        with open(self.path, "rb") as f:
            f.seek(off)
            return f.read(n)

    def write(self, off, data):
        with open(self.path, "r+b") as f:
            f.seek(off)
            f.write(data)

    # ---- views ----
    def targets(self):
        t = [{"kind": "mtd", "name": "spi-nand0", "size": self.flash_bytes, "whole": True}]
        t += [{"kind": "mtd", "name": n, "size": s, "whole": False}
              for n, (o, s) in self.mtd.items()]
        t += [{"kind": "ubi", "name": n, "size": s, "whole": False}
              for n, (o, s) in self.volumes.items()]
        return t

    def device(self):
        d = {"model": "Gemtek XG2010G",
             "version": "U-Boot 2026.07-wiro-gmock (SIMULATION)",
             "ubi": True, "rebuild": self.rebuilt,
             "flash_bytes": self.flash_bytes, "ram_bytes": 512 * M}
        if self.restore_adv is not None:
            d["xr_restore"] = self.restore_adv
        return d

    def snapshot(self):
        s = {"upload_id": self.upload_id, "state": self.state, "busy": self.busy,
             "code": self.code, "output": self.output, "id": self.task_id,
             "phase": self.phase, "download_id": self.download_id,
             "download_size": self.download_size,
             "progress_done": 0, "progress_total": 0}
        if self.restore_adv is not None:
            s["physical"] = {"version": 2, "boot_done": self.phys["boot_done"],
                             "experimental": True, "deployable": False,
                             "bootloader_supported": False,
                             **{k: self.phys[k] for k in
                                ("session", "state", "offset", "length", "next_offset",
                                 "sha256", "readback_sha256")}}
        return s

    # ---- operations ----
    def run(self, body: dict, reply_override=None):
        op = body.get("operation")
        with self.lock:
            self.code = 0
            self.phase = ""
            self.task_id += 1
            self.busy = False
            self.state = "done"
            if op in self.fail_ops:
                return self._err(f"injected failure for {op}")
            if op == "ubi-rebuild":
                for off, size in self.volumes.values():
                    self.write(off, b"\xff" * size)
                self.rebuilt = True
                self.output = "UBI rebuilt with empty base volumes"
                return
            if op == "reset":
                self.state = "idle"
                self.output = "resetting"
                return
            data = self._take_upload()
            uid = int(body.get("upload_id", 0))
            if op == "flash-bl2":
                if uid != self.upload_id:
                    return self._err("upload id mismatch")
                off, size = self.mtd["bl2"]
                if len(data) > size:
                    return self._err("BL2 larger than bl2 partition")
                self.write(off, data)
                if self.read(off, len(data)) != data:
                    return self._err("BL2 readback mismatch")
                self.output = "BL2 written and verified"
                return
            if op == "flash-uboot":
                if uid != self.upload_id:
                    return self._err("upload id mismatch")
                off, size = self.volumes["fip"]
                if len(data) > size:
                    return self._err("FIP larger than fip volume")
                self.write(off, data)
                if self.read(off, len(data)) != data:
                    return self._err("FIP readback mismatch")
                self.output = f"FIP written and verified ({len(data)} bytes)"
                return
            if op == "flash-board-data":
                vol = str(body.get("target", ""))
                if vol not in self.volumes:
                    return self._err("unknown UBI volume")
                off, size = self.volumes[vol]
                if len(data) > size:
                    return self._err("identity larger than volume")
                self.write(off, data)
                if self.read(off, len(data)) != data:
                    return self._err("identity readback mismatch")
                self.output = f"Wrote and verified {len(data)} bytes in UBI volume '{vol}'"
                return
            if op == "flash":
                off, size = self.volumes["fit"]
                if len(data) > size:
                    return self._err("firmware larger than fit volume")
                self.write(off, data)
                back = self.read(off, len(data))
                if back != data:
                    return self._err("fit readback mismatch")
                self.output = (f"Firmware written to UBI volume 'fit'; "
                               f"readback CRC {zlib.crc32(back) & 0xFFFFFFFF:08x}")
                return
            if op == "write":
                if str(body.get("target")) != "spi-nand0":
                    return self._err("raw target must be spi-nand0")
                off = int(body.get("offset", -1))
                if off < 0 or off % ERASE or len(data) % ERASE:
                    return self._err("raw write not erase aligned")
                for bb in sorted(self.bad_blocks):
                    if off <= bb < off + len(data):
                        self.output = f"Skipping bad block 0x{bb:x}"
                        return
                self.write(off, data)
                if self.read(off, len(data)) != data:
                    return self._err("raw readback mismatch")
                self.output = f"Wrote and verified {len(data)} bytes at 0x{off:x}"
                return
            if op in ("physical-open", "physical-window", "physical-boot"):
                return self._physical_op(body, reply_override)
            return self._err(f"unknown operation {op}")

    def _physical_op(self, body, reply_override):
        op = body["operation"]
        session = int(body.get("session", 0))
        adv = self.restore_adv or {}
        boot_win = int(adv.get("boot_window", 0))
        if op == "physical-open":
            if self.phys["session"] not in (0, session):
                return self._err("restore session already owned")
            self.phys = {"session": session, "state": 0, "offset": 0, "length": 0,
                         "next_offset": boot_win, "boot_done": 0,
                         "sha256": ZERO64, "readback_sha256": ZERO64}
            self.phase = "done"
            self.output = "physical precheck sweep"
            self._queue(reply_override, session, queued_phys=dict(self.phys, session=0))
            return
        if session != self.phys["session"]:
            return self._err("wrong restore session")
        data = self._take_upload()
        if op == "physical-window":
            off = int(body.get("offset", -1))
            size = int(body.get("size", -1))
            digest = str(body.get("sha256", ""))
            if off != self.phys["next_offset"] or size != len(data) \
                    or hashlib.sha256(data).hexdigest() != digest:
                return self._err("window does not match the staged upload")
            self.write(off, data)
            back = self.read(off, len(data))
            if back != data:
                self.phys["state"] = 3
                return self._err("window readback mismatch")
            self.phys.update(state=4, offset=off, length=size,
                             next_offset=off + size, boot_done=0,
                             sha256=digest,
                             readback_sha256=hashlib.sha256(back).hexdigest())
            self.phase = "done"
            self.output = "physical window verified"
            self._queue(reply_override, session, queued_phys={
                "session": session, "state": 0, "offset": off, "length": size,
                "next_offset": off, "boot_done": 0, "sha256": digest,
                "readback_sha256": ZERO64})
            return
        if op == "physical-boot":
            digest = str(body.get("sha256", ""))
            if len(data) != boot_win or hashlib.sha256(data).hexdigest() != digest:
                return self._err("boot window is not the full 2 MiB image")
            if self.phys["next_offset"] != self.flash_bytes:
                return self._err("boot window staged before complete coverage")
            self.write(0, data)
            back = self.read(0, len(data))
            if back != data:
                self.phys["state"] = 3
                return self._err("boot readback mismatch")
            self.phys.update(state=4, offset=0, length=boot_win,
                             next_offset=self.flash_bytes, boot_done=1,
                             sha256=digest,
                             readback_sha256=hashlib.sha256(back).hexdigest())
            self.phase = "done"
            self.output = "physical boot window verified"
            self._queue(reply_override, session, queued_phys=dict(self.phys, state=0,
                                                                 readback_sha256=ZERO64,
                                                                 boot_done=0))
            return
        return self._err("bad physical operation")

    def _queue(self, reply_override, session, queued_phys):
        """Hand back a 'queued' reply while the stored state is already final."""
        if reply_override is None:
            return
        reply_override.clear()
        reply_override.update({"id": self.task_id, "upload_id": self.upload_id,
                               "state": "queued", "busy": True, "phase": "queued",
                               "code": 0, "output": "", "download_id": 0,
                               "download_size": 0,
                               "physical": {"version": 2, "experimental": True,
                                            "deployable": False,
                                            "bootloader_supported": False,
                                            **queued_phys}})

    def _err(self, msg):
        self.code = 2
        self.state = "error"
        self.output = msg

    def _take_upload(self):
        if not self.upload_path or not os.path.exists(self.upload_path):
            return b""
        with open(self.upload_path, "rb") as f:
            return f.read()


def make_handler(store: Store):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def _empty(self, code):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/api/device":
                return self._json(store.device())
            if p == "/api/storage":
                return self._json({"targets": store.targets()})
            if p == "/api/task":
                return self._json(store.snapshot())
            m = re.fullmatch(r"/api/download/(\d+)/(\d+)/(\d+)", p)
            if m:
                tid, off, n = (int(x) for x in m.groups())
                with store.lock:
                    if store.download_id != tid or not store.lease:
                        return self._empty(409)
                    kind, name, base, total, served = store.lease
                    if served != off or off + n > total:
                        return self._empty(409)
                    data = store.read(base + off, n)
                    store.lease = (kind, name, base, total, off + n)
                    if off + n >= total:
                        store.busy = False
                        store.download_id = 0
                        store.lease = None
                        store.state = "done"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self._empty(404)

        def do_POST(self):
            p, _, query = self.path.partition("?")
            sess = 0
            if query.startswith("session="):
                sess = int(query.split("=", 1)[1])
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n)
            if p in ("/api/upload", "/api/physical-upload", "/api/upload-boot"):
                with store.lock:
                    if p == "/api/physical-upload" and store.phys["session"] != sess:
                        return self._json(store.snapshot())
                    if p in ("/api/physical-upload", "/api/upload-boot") \
                            and store.phys["next_offset"] != store.flash_bytes \
                            and p == "/api/upload-boot":
                        return self._json(store.snapshot())
                    store.upload_id += 1
                    path = os.path.join(os.path.dirname(store.path), "upload.bin")
                    with open(path, "wb") as f:
                        f.write(body)
                    store.upload_path = path
                    store.state = "idle"
                    store.phase = "ready"
                    store.busy = False
                    store.code = 0
                return self._json(store.snapshot())
            if p == "/api/task":
                obj = json.loads(body.decode() or "{}")
                with store.lock:
                    if obj.get("operation") == "backup":
                        kind, name = obj.get("kind"), obj.get("target")
                        off = int(obj.get("offset", 0))
                        size = int(obj.get("size", 0))
                        if kind == "mtd" and name == "spi-nand0":
                            base, total = off, size or (store.flash_bytes - off)
                        elif kind == "mtd" and name in store.mtd:
                            base, total = store.mtd[name][0] + off, size or (store.mtd[name][1] - off)
                        elif kind == "ubi" and name in store.volumes:
                            base, total = store.volumes[name][0], size or store.volumes[name][1]
                        else:
                            return self._json(store.snapshot())
                        store.task_id += 1
                        store.state = "done"
                        store.busy = True
                        store.phase = "backup-ready"
                        store.code = 0
                        store.output = "backup ready"
                        store.download_id = store.task_id
                        store.download_size = total
                        store.lease = (kind, name, base, total, 0)
                        return self._json(store.snapshot())
                    reply = None
                    if obj.get("operation", "").startswith("physical"):
                        reply = {}
                        store.run(obj, reply_override=reply)
                    else:
                        store.run(obj)
                    return self._json(reply if reply is not None else store.snapshot())
            self._empty(404)

    return H


def serve(path: str, host="127.0.0.1", port=0, **kw):
    store = Store(path, **kw)
    httpd = ThreadingHTTPServer((host, port), make_handler(store))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, store, f"http://{host}:{httpd.server_address[1]}"