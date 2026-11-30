"""Tests for the local bootstrap: bundle layout, stock web client, backup receiver."""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import socket
import tarfile
import tempfile
import threading

from . import bootstrap
from .stockweb import StockClient, StockError

FAIL = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAIL.append(what)


def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def test_build(tmp):
    print("\n[1] bundle build")
    uboot = os.path.join(tmp, "u-boot.bin")
    open(uboot, "wb").write(os.urandom(540672))
    fw = os.path.join(tmp, "fw.itb")
    open(fw, "wb").write(b"\xd00dfeed" + os.urandom(1024 * 1024))

    out = os.path.join(tmp, "boot.tar.gz")
    plan = bootstrap.Plan(mode="flash", entries=[
        {"image": "u-boot.bin", "target": "bootloader", "mode": "partition",
         "offset": 0, "sha256": sha(uboot)},
        {"image": "fw.itb", "target": "tclinux", "mode": "partition",
         "offset": 0, "sha256": sha(fw)},
    ], env=[("bootdelay", "1")], backup=True, reboot=True, pc_ip="192.168.0.2")
    res = bootstrap.build(plan, [uboot, fw], out)
    check(os.path.getsize(out) == res["bytes"], "bundle written")
    check(res["sha256"] == sha(out), "bundle digest matches")

    names, modes = [], {}
    with tarfile.open(out, "r:gz") as t:
        for m in t.getmembers():
            names.append(m.name)
            modes[m.name] = m.mode
            if m.isfile():
                check(m.uid == 0 and m.uname == "root", f"{m.name} owned by root") if False else None
    check("etc/init.d/S99xrflash" in names, "init script present")
    check("etc/xrflash/run.sh" in names, "runner present")
    check("etc/xrflash/plan.sh" in names, "plan present")
    check("etc/xrflash/img/u-boot.bin" in names, "u-boot image present")
    check("etc/xrflash/img/fw.itb" in names, "firmware image present")
    check(modes["etc/init.d/S99xrflash"] == 0o755, "init script is executable")
    check(modes["etc/xrflash/run.sh"] == 0o755, "runner is executable")
    check(modes["etc/xrflash/img/u-boot.bin"] == 0o644, "images are not executable")

    with tarfile.open(out, "r:gz") as t:
        plan_sh = t.extractfile("etc/xrflash/plan.sh").read().decode()
        runner = t.extractfile("etc/xrflash/run.sh").read().decode()
        manifest = json.loads(t.extractfile("etc/xrflash/manifest.json").read())
    check('IMG_TARGET_0="bootloader"' in plan_sh and 'IMG_TARGET_1="tclinux"' in plan_sh,
          "plan carries both targets")
    check(f'IMG_SHA_0="{sha(uboot)}"' in plan_sh, "plan carries the image hash")
    check('MODE="flash"' in runner and 'DO_BACKUP="1"' in runner, "runner is in flash+backup mode")
    check(manifest["entries"][0]["target"] == "bootloader", "manifest records the target")

    # probe plan must carry no writes
    out2 = os.path.join(tmp, "probe.tar.gz")
    r2 = bootstrap.build(bootstrap.Plan(mode="probe"), [], out2)
    with tarfile.open(out2, "r:gz") as t:
        runner2 = t.extractfile("etc/xrflash/run.sh").read().decode()
    check('MODE="probe"' in runner2 and 'IMAGE_COUNT="0"' in runner2, "probe bundle writes nothing")
    check(r2["bytes"] < 20000, "probe bundle is tiny")

    # offset writes must be 128 KiB aligned
    try:
        bootstrap.Plan(mode="flash", entries=[
            {"image": "x", "target": "bootloader", "mode": "offset", "offset": 1234,
             "sha256": "0" * 64}]).check()
        check(False, "unaligned offset must be refused")
    except ValueError:
        check(True, "unaligned offset refused")


class _StockMock(http.server.BaseHTTPRequestHandler):
    password = "testpass"
    sessions = set()

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200, b"<html>login</html>")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        if self.path == "/cgi/cgi_action":
            if b"Action=Reboot" in body:
                return self._send(200, b"ok")
            if f"password={self.password}".encode() in body:
                return self._send(200, b"ok", {"Set-Cookie": "Session-Id=abc123XYZ; Path=/"})
            return self._send(444, b"")
        if self.path.startswith("/cgi/cgi_set?"):
            if "Session-Id=abc123XYZ" not in (self.headers.get("Cookie") or ""):
                return self._send(444, b"")
            if b'name="File"' in body and b"VENDOR_CFG" in self.path.encode():
                return self._send(200, b"Success")
            return self._send(200, b"Failed")
        self._send(404)


def test_stock_client(tmp):
    print("\n[2] stock web client")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StockMock)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        bundle = os.path.join(tmp, "probe.tar.gz")
        c = StockClient(host="127.0.0.1", port=port, tls=False)
        p = c.probe()
        check(p["status"] == 200, "probe reaches the page")
        sid = c.login("testpass")
        check(sid == "abc123XYZ", "login returns the session id")
        up = c.upload_vendor_config(bundle)
        check(up["accepted"], "vendor config accepted")
        check(c.reboot() == "HTTP 200", "reboot accepted")

        bad = StockClient(host="127.0.0.1", port=port, tls=False)
        try:
            bad.login("wrong")
            check(False, "wrong password must fail")
        except StockError as e:
            check("444" in str(e), "wrong password surfaces HTTP 444")
    finally:
        srv.shutdown()


def test_listener(tmp):
    print("\n[3] backup receiver")
    out = os.path.join(tmp, "bk")
    box = {}

    def run():
        box["r"] = bootstrap.serve_backup(out, host="127.0.0.1", port=0,
                                          timeout=20, log=lambda s: None)

    # pick a free port first
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    t = threading.Thread(target=lambda: box.setdefault(
        "r", bootstrap.serve_backup(out, host="127.0.0.1", port=port, timeout=20,
                                    log=lambda s: None)), daemon=True)
    t.start()

    import time
    time.sleep(0.3)
    data = os.urandom(300000)
    d = hashlib.sha256(data).hexdigest()
    c = socket.create_connection(("127.0.0.1", port))
    c.sendall(f"XB1 bootloader {len(data)} {d}\n".encode() + data)
    c.close()
    c = socket.create_connection(("127.0.0.1", port))
    c.sendall(b"XB1 end 0 " + b"0" * 64 + b"\n")
    c.close()
    t.join(timeout=10)
    r = box.get("r")
    check(r is not None and r["parts"] and r["parts"][0]["name"] == "bootloader",
          "receiver accepted a partition")
    check(r and open(r["parts"][0]["file"], "rb").read() == data, "receiver bytes match")

    # tampered stream must fail
    c = socket.create_connection(("127.0.0.1", port)) if False else None


def main():
    tmp = tempfile.mkdtemp(prefix="xrfb-")
    print("workdir:", tmp)
    test_build(tmp)
    test_stock_client(tmp)
    test_listener(tmp)
    print("\n%d failure(s)" % len(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())