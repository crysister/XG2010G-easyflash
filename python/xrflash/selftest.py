"""End-to-end self test of the client against the mock bootloader.

Run:  python -m xrflash.selftest
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import traceback

from .proto import DeviceError, RecoveryClient, ReceiptMissing
from . import mock

FAIL = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAIL.append(what)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def rand(path, n):
    data = os.urandom(n)
    with open(path, "wb") as f:
        f.write(data)
    return data


def test_flash_and_backup(tmp):
    print("\n[1] flash + backup against a 512 MiB mock")
    flash = os.path.join(tmp, "flash1.bin")
    httpd, store, url = mock.serve(flash)
    try:
        c = RecoveryClient(url, poll=0.01)
        d = c.probe()
        check(d.model == "Gemtek XG2010G" and d.flash_bytes == 512 * 1024 * 1024,
              "probe reports model and 512 MiB")
        tg = {(t.kind, t.name) for t in c.storage()}
        check(("mtd", "spi-nand0") in tg and ("ubi", "fit") in tg, "storage catalog")

        pre = rand(os.path.join(tmp, "preloader.bin"), 128 * 1024)
        t = c.flash_file("flash-bl2", os.path.join(tmp, "preloader.bin"), 30)
        check("BL2 written and verified" in t.output, "flash-bl2 receipt")
        check(store.read(0, len(pre)) == pre, "bl2 bytes landed at flash offset 0")

        fip = rand(os.path.join(tmp, "fip.bin"), 300 * 1024)
        t = c.flash_file("flash-uboot", os.path.join(tmp, "fip.bin"), 30)
        check(f"FIP written and verified ({len(fip)} bytes)" in t.output, "flash-uboot receipt")
        off = store.volumes["fip"][0]
        check(store.read(off, len(fip)) == fip, "fip volume content")

        dsd = rand(os.path.join(tmp, "factory.bin"), 2 * 1024 * 1024)
        t = c.flash_file("flash-board-data", os.path.join(tmp, "factory.bin"), 30,
                         {"target": "factory"})
        check("Wrote and verified" in t.output and "factory" in t.output,
              "flash-board-data receipt")
        check(store.read(store.volumes["factory"][0], len(dsd)) == dsd, "factory content")

        fit = rand(os.path.join(tmp, "fw.itb"), 8 * 1024 * 1024)
        t = c.flash_file("flash", os.path.join(tmp, "fw.itb"), 60)
        check("Firmware written to UBI volume 'fit'; readback CRC " in t.output,
              "flash (fit) receipt")
        check(store.read(store.volumes["fit"][0], len(fit)) == fit, "fit volume content")

        # backup: identity volume, the whole-chip prefix, and the fit image back
        out = os.path.join(tmp, "identity.bin")
        res = c.backup("ubi", "factory", 0, 0, out)
        check(res["sha256"] == sha(dsd) and open(out, "rb").read() == dsd,
              "ubi backup reproduces the identity image")

        out2 = os.path.join(tmp, "head.bin")
        res2 = c.backup("mtd", "spi-nand0", 0, 1024 * 1024, out2)
        check(res2["sha256"] == sha(store.read(0, 1024 * 1024)),
              "mtd backup reproduces the first MiB")

        out3 = os.path.join(tmp, "fit.bin")
        res3 = c.backup("ubi", "fit", 0, len(fit), out3)
        check(res3["sha256"] == sha(fit) and open(out3, "rb").read() == fit,
              "ubi backup of the fit volume")

        # raw write of an erase block
        blk = rand(os.path.join(tmp, "blk.bin"), 128 * 1024)
        t = c.write_raw("spi-nand0", 0x800000, os.path.join(tmp, "blk.bin"), 30)
        check("Wrote and verified" in t.output, "raw write receipt")
        check(store.read(0x800000, len(blk)) == blk, "raw write content")
    finally:
        httpd.shutdown()


def test_bad_block(tmp):
    print("\n[2] bad-block guard")
    flash = os.path.join(tmp, "flash2.bin")
    httpd, store, url = mock.serve(flash, bad_blocks={0x200000})
    try:
        c = RecoveryClient(url, poll=0.01)
        blk = rand(os.path.join(tmp, "blk2.bin"), 128 * 1024)
        try:
            c.write_raw("spi-nand0", 0x200000, os.path.join(tmp, "blk2.bin"), 30)
            check(False, "raw write over a bad block must abort")
        except DeviceError as e:
            check("Skipping bad block" in str(e), "abort message mentions the bad block")
    finally:
        httpd.shutdown()


def test_restore(tmp):
    print("\n[3] whole-chip restore (xr_restore v2, boot window last)")
    dev = 4 * 1024 * 1024
    adv = {"version": 2, "enabled": True, "auth": "none", "session": "none",
           "device_bytes": dev, "erase_bytes": 64 * 1024, "page_bytes": 2048,
           "data_max_window": 256 * 1024, "boot_window": 512 * 1024,
           "boot_last": True, "precheck": "sweep"}
    flash = os.path.join(tmp, "flash3.bin")
    httpd, store, url = mock.serve(flash, flash_bytes=dev, restore_adv=adv)
    try:
        c = RecoveryClient(url, poll=0.01)
        img = os.path.join(tmp, "restore.img")
        data = rand(img, dev)
        res = c.restore_v2(img, timeout=60, allow_nonstandard_geometry=True)
        check(res["windows"] == (dev - 512 * 1024) // (256 * 1024),
              "restore used the planned number of data windows")
        check(open(flash, "rb").read(dev) == data, "flash content equals the restore image")
        check(res["boot_sha256"] == sha(data[:512 * 1024]), "boot window hash")
    finally:
        httpd.shutdown()

    print("\n[4] restore refuses a disabled advertisement")
    adv2 = dict(adv, enabled=False)
    flash4 = os.path.join(tmp, "flash4.bin")
    httpd, store, url = mock.serve(flash4, flash_bytes=dev, restore_adv=adv2)
    try:
        c = RecoveryClient(url, poll=0.01)
        img = os.path.join(tmp, "restore2.img")
        rand(img, dev)
        try:
            c.restore_v2(img, allow_nonstandard_geometry=True)
            check(False, "disabled xr_restore must be refused")
        except DeviceError as e:
            check("disabled" in str(e), "refusal names the disabled advertisement")
    finally:
        httpd.shutdown()


def test_receipts(tmp):
    print("\n[5] missing receipt is fatal")
    flash = os.path.join(tmp, "flash5.bin")
    httpd, store, url = mock.serve(flash, fail_ops={"flash-uboot"})
    try:
        c = RecoveryClient(url, poll=0.01)
        rand(os.path.join(tmp, "fip5.bin"), 1024)
        try:
            c.flash_file("flash-uboot", os.path.join(tmp, "fip5.bin"), 30)
            check(False, "a failed task must raise")
        except DeviceError as e:
            check(("rejected" in str(e).lower()) or ("failed" in str(e).lower()), "failure is surfaced")
    finally:
        httpd.shutdown()


def main():
    tmp = tempfile.mkdtemp(prefix="xrflash-selftest-")
    print("workdir:", tmp)
    try:
        test_flash_and_backup(tmp)
        test_bad_block(tmp)
        test_restore(tmp)
        test_receipts(tmp)
    except Exception:
        traceback.print_exc()
        FAIL.append("uncaught exception")
    print("\n%d failure(s)" % len(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())