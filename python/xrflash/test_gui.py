"""GUI-side tests: session operations (headless) and window construction (if a display exists)."""
from __future__ import annotations

import hashlib
import os
import tempfile

from . import guimodel, mock
from .guimodel import Session

FAIL = []


def check(c, w):
    print(("  ok   " if c else "  FAIL ") + w)
    if not c:
        FAIL.append(w)


def test_session(tmp):
    print("\n[1] session against a local flash-mode device")
    flash = os.path.join(tmp, "flash.bin")
    httpd, store, url = mock.serve(flash)
    try:
        logs = []
        s = Session(log=logs.append)
        d = s.connect(url)
        check(d.model == "Gemtek XG2010G", "connect/probe")
        tg = s.storage()
        check(any(t.name == "spi-nand0" for t in tg), "storage listed")

        out = os.path.join(tmp, "head.bin")
        r = s.backup("mtd", "spi-nand0", 0, 1024 * 1024, out,
                     on_progress=lambda p, t: None)
        check(r["sha256"] == hashlib.sha256(open(out, "rb").read()).hexdigest(),
              "backup hash matches the file")

        ident = os.path.join(tmp, "dsd.bin")
        r2 = s.identity(ident)
        check(os.path.getsize(ident) == 2 * 1024 * 1024, "identity is 2 MiB")

        pre = os.path.join(tmp, "pre.bin")
        open(pre, "wb").write(os.urandom(128 * 1024))
        t = s.flash("flash-bl2", pre)
        check("BL2 written and verified" in (t.output or ""), "flash-bl2 receipt")

        fw = os.path.join(tmp, "fw.itb")
        open(fw, "wb").write(b"\xd00dfeed" + os.urandom(2 * 1024 * 1024))
        t = s.flash("flash", fw, on_progress=lambda p, n: None)
        check("readback CRC" in (t.output or ""), "firmware receipt")

        res = s.backup_all(os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "layouts", "xr2010g-stock.json"),
            os.path.join(tmp, "all"))
        check(os.path.getsize(res["image"]) == 512 * 1024 * 1024,
              "backup-all produces a 512 MiB image")
        check(len(res["sha256"]) == 64, "backup-all digest")
        check(any("演示" not in x for x in logs) or logs, "session logged")
    finally:
        httpd.shutdown()


def test_window(tmp):
    print("\n[2] window construction and backup gate")
    try:
        from tkinter import Tk
        from .guiapp import App
    except Exception as e:  # noqa: BLE001
        print("  skip: no Tk available:", e)
        return
    try:
        root = Tk()
        root.withdraw()
    except Exception as e:  # noqa: BLE001
        print("  skip: no display:", e)
        return
    try:
        app = App(root)
        root.update_idletasks()
        check(app.gate_lbl.cget("text").startswith("备份门禁：未通过"), "gate starts closed")
        check(str(app.btns["flash-bl2"].cget("state")) == "disabled",
              "bootloader write disabled")
        # fake a completed whole backup
        fake = os.path.join(tmp, "whole.bin")
        open(fake, "wb").write(b"\xff" * (128 * 1024))
        app._gate_pass("whole", fake, "0" * 64)
        root.update_idletasks()
        check("已通过" in app.gate_lbl.cget("text"), "gate opens after a whole backup")
        check(str(app.btns["flash-bl2"].cget("state")) == "normal", "bootloader write enabled")
        app.on_close()
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def main():
    tmp = tempfile.mkdtemp(prefix="xrflash-gui-")
    print("workdir:", tmp)
    test_session(tmp)
    test_window(tmp)
    print("\n%d failure(s)" % len(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())