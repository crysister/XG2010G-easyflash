#!/usr/bin/env python3
"""Merge the package into one self-contained script (and optionally an EXE).

The output has no local imports: every class and helper lives in one file, so a
user only needs one artifact.  A tiny built-in flash-mode stub powers
`--selftest`, which proves the client works without any hardware.
"""
from __future__ import annotations

import os
import py_compile
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(HERE, "xrflash")
OUT_DIR = os.path.join(HERE, "dist")
TARGET = os.path.join(OUT_DIR, "XG2010G_Toolkit.pyw")

ORDER = ["proto.py", "stockweb.py", "bootstrap.py", "netutil.py",
         "guimodel.py", "guiapp.py"]

HEADER = '''#!/usr/bin/env python3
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
'''

FOOTER = r'''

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
    ap = argparse.ArgumentParser(prog="XR2010G_Toolkit", description="XR2010G 刷机工具箱（单文件）")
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
'''

REL = re.compile(r"^from \.\S+ import .*$|^from \. import .*$", re.M)


def strip_module(path):
    src = open(path, "r", encoding="utf-8").read()
    src = REL.sub("", src)
    # remove per-module __main__ blocks and argparse CLIs that would collide
    src = re.sub(r'\nif __name__ == "__main__":\n(?:.*\n)*', "\n", src)
    return src


def build():
    os.makedirs(OUT_DIR, exist_ok=True)
    imports = """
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
"""
    parts = [HEADER, imports]
    for name in ORDER:
        parts.append(f"\n\n# {'=' * 70}\n# {name}\n# {'=' * 70}\n")
        parts.append(strip_module(os.path.join(PKG, name)))
    parts.append(FOOTER)
    out = "\n".join(parts).replace("XR2010G", "XG2010G")
    out = re.sub(r"(?m)^from __future__ import annotations\s*$", "", out)
    out = out.replace('"""\n', '"""\nfrom __future__ import annotations\n', 1)
    with open(TARGET, "w", encoding="utf-8", newline="\n") as f:
        f.write(out)
    py_compile.compile(TARGET, doraise=True)
    print(f"built {TARGET} ({os.path.getsize(TARGET)} bytes)")
    return TARGET


if __name__ == "__main__":
    build()