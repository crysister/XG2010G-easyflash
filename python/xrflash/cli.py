#!/usr/bin/env python3
"""xrflash -- backup / flash a device that exposes the network flash-mode API.

Read-only by default.  Destructive subcommands need --yes, and anything that
touches the boot chain needs --allow-bootloader as well.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time

from .proto import DeviceError, RecoveryClient, ReceiptMissing

FIT_MAGIC = b"\xd0\x0d\xfe\xed"
DESTRUCTIVE = {"ubi-rebuild", "flash-bl2", "flash-uboot", "flash-board-data",
               "flash-fit", "write-raw", "restore"}
BOOT_CHAIN = {"flash-bl2", "flash-uboot", "write-raw", "restore"}


def _num(s: str) -> int:
    s = str(s).strip()
    return int(s, 16) if s.lower().startswith("0x") else int(s, 10)


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Journal:
    def __init__(self, path):
        self.path = path
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)

    def write(self, event: dict):
        event = {"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **event}
        line = json.dumps(event, ensure_ascii=False)
        print(line, file=sys.stderr)
        if self.path:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")


def _load_layout(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        lay = json.load(f)
    parts = lay["parts"]
    total = lay.get("total_bytes") or (max(p["offset"] + p["length"] for p in parts))
    seen = 0
    for p in sorted(parts, key=lambda x: x["offset"]):
        if p["offset"] != seen:
            raise SystemExit(f"layout gap/overlap at {seen:#x} ({p['role']})")
        seen += p["length"]
    if seen != total:
        raise SystemExit(f"layout covers {seen} bytes but total is {total}")
    lay["total_bytes"] = total
    return lay


def cmd_probe(c, a):
    return {"device": vars(c.probe())}


def cmd_storage(c, a):
    return {"targets": [vars(t) for t in c.storage()]}


def cmd_task(c, a):
    return {"task": c.task().raw}


def cmd_identity(c, a):
    """Read the 2 MiB identity area (UBI 'factory' volume, else the legacy dsd MTD)."""
    targets = c.storage()
    vol = [t for t in targets if t.kind == "ubi" and t.name == a.volume]
    if len(vol) == 1 and vol[0].size >= a.length:
        kind, name, off = "ubi", a.volume, 0
    else:
        kind, name, off = "mtd", a.mtd, a.offset
    res = c.backup(kind, name, off, a.length, a.out,
                   on_progress=lambda p, t: print(f"\r{p}/{t}", end="", file=sys.stderr))
    print(file=sys.stderr)
    return {"identity": res, "source": f"{kind}:{name}@{off:#x}"}


def cmd_backup(c, a):
    res = c.backup(a.kind, a.name, a.offset, a.size, a.out,
                   segment=a.segment,
                   on_progress=lambda p, t: print(f"\r{p}/{t}", end="", file=sys.stderr))
    print(file=sys.stderr)
    return {"backup": res}


def cmd_backup_all(c, a):
    lay = _load_layout(a.layout)
    targets = c.storage()
    have = {(t.kind, t.name): t for t in targets}
    os.makedirs(a.out, exist_ok=True)
    image = os.path.join(a.out, "restore-fullflash.bin")
    tmp = image + ".partial"
    parts_out = []
    h_full = hashlib.sha256()
    with open(tmp, "wb") as out:
        for p in sorted(lay["parts"], key=lambda x: x["offset"]):
            if out.tell() != p["offset"]:
                raise SystemExit("internal: layout position drift")
            kind = p.get("kind", "mtd")
            name = p.get("name", p["role"])
            t = have.get((kind, name))
            captured = False
            if t is not None and getattr(t, "size", 0) >= p["length"]:
                seg = os.path.join(a.out, f".{p['role']}.bin")
                print(f"[backup] {p['role']}: {kind}:{name} {p['length']} bytes", file=sys.stderr)
                res = c.backup(kind, name, p.get("source_offset", 0), p["length"], seg,
                               on_progress=lambda x, y: print(f"\r  {x}/{y}", end="", file=sys.stderr))
                print(file=sys.stderr)
                if res["sha256"] != _sha(seg):
                    raise SystemExit(f"local hash mismatch for {p['role']}")
                with open(seg, "rb") as f:
                    while True:
                        b = f.read(1 << 20)
                        if not b:
                            break
                        out.write(b)
                        h_full.update(b)
                os.remove(seg)
                captured = True
                digest = res["sha256"]
            else:
                reason = "not advertised" if t is None else f"too small ({t.size})"
                print(f"[backup] {p['role']}: filling 0x{lay.get('fill', 255):02x} ({reason})",
                      file=sys.stderr)
                fill = bytes([lay.get("fill", 0xFF)]) * (1 << 20)
                left = p["length"]
                h_part = hashlib.sha256()
                while left:
                    n = min(len(fill), left)
                    out.write(fill[:n])
                    h_full.update(fill[:n])
                    h_part.update(fill[:n])
                    left -= n
                digest = h_part.hexdigest()
            parts_out.append({"role": p["role"], "offset": p["offset"], "length": p["length"],
                              "sha256": digest, "captured": captured})
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, image)
    full = h_full.hexdigest()
    with open(os.path.join(a.out, "SHA256.txt"), "w", encoding="utf-8") as f:
        f.write(f"{full}  restore-fullflash.bin\n")
    info = {
        "kind": "xrflash-backup", "format": 1,
        "createdUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "device": vars(c.probe()), "layout": lay.get("name", os.path.basename(a.layout)),
        "image": "restore-fullflash.bin", "imageSha256": full,
        "unavailableFilled": lay.get("fill", 0xFF),
        "parts": parts_out,
    }
    with open(os.path.join(a.out, "backup-info.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, indent=2)
    return {"backup": {"dir": a.out, "image": image, "sha256": full,
                       "bytes": os.path.getsize(image), "parts": len(parts_out)}}


def _require_yes(a, what):
    if a.dry_run:
        print(f"[dry-run] would run: {what}", file=sys.stderr)
        return False
    if not a.yes:
        raise SystemExit(f"{what} writes to the device; re-run with --yes to confirm")
    return True


def cmd_ubi_rebuild(c, a):
    if _require_yes(a, "ubi-rebuild (wipes all UBI volumes)"):
        t = c.run_task({"operation": "ubi-rebuild", "upload_id": 0}, a.timeout)
        if "UBI rebuilt" not in (t.output or ""):
            raise ReceiptMissing(f"ubi-rebuild without receipt: {t.output[:200]!r}")
        return {"task": t.raw}


def _flash(c, a, op, extra=None):
    if not os.path.isfile(a.file):
        raise SystemExit(f"no such file: {a.file}")
    size = os.path.getsize(a.file)
    # FIT sanity for firmware images
    if op == "flash":
        with open(a.file, "rb") as f:
            if f.read(4) != FIT_MAGIC:
                raise SystemExit("firmware is not a FIT image (expected magic 0xd00dfeed)")
    if a.sha256 and _sha(a.file) != a.sha256.lower():
        raise SystemExit("file hash does not match --sha256")
    if _require_yes(a, f"{op} {a.file} ({size} bytes)"):
        t = c.flash_file(op, a.file, a.timeout, extra or {},
                         on_progress=lambda p, n: print(f"\r  upload {p}/{n}", end="", file=sys.stderr))
        print(file=sys.stderr)
        return {"task": t.raw, "file": a.file, "bytes": size, "sha256": _sha(a.file)}
    return {"dry_run": True, "op": op, "file": a.file, "bytes": size}


def cmd_flash_bl2(c, a):
    return _flash(c, a, "flash-bl2")


def cmd_flash_uboot(c, a):
    return _flash(c, a, "flash-uboot")


def cmd_flash_board_data(c, a):
    return _flash(c, a, "flash-board-data", {"target": a.volume})


def cmd_flash_fit(c, a):
    return _flash(c, a, "flash")


def cmd_write_raw(c, a):
    if not os.path.isfile(a.file):
        raise SystemExit(f"no such file: {a.file}")
    size = os.path.getsize(a.file)
    if a.offset % 131072 or size % 131072:
        raise SystemExit("raw writes must be 128 KiB aligned (offset and length)")
    if _require_yes(a, f"raw write {size} bytes at {a.offset:#x} to spi-nand0"):
        t = c.write_raw("spi-nand0", a.offset, a.file, a.timeout)
        return {"task": t.raw, "offset": a.offset, "bytes": size, "sha256": _sha(a.file)}
    return {"dry_run": True, "offset": a.offset, "bytes": size}


def cmd_restore(c, a):
    if not os.path.isfile(a.image):
        raise SystemExit(f"no such file: {a.image}")
    if _require_yes(a, f"whole-chip restore from {a.image}"):
        res = c.restore_v2(a.image, timeout=a.timeout,
                           allow_nonstandard_geometry=a.allow_nonstandard_geometry,
                           on_progress=lambda p, t: print(f"\r  {p}/{t}", end="", file=sys.stderr))
        print(file=sys.stderr)
        return {"restore": res}
    return {"dry_run": True, "image": a.image}


def cmd_reset(c, a):
    if _require_yes(a, "reset"):
        c.reset()
        return {"reset": "sent"}


COMMON = {
    ("--host",): dict(default="http://192.168.255.1", help="flash-mode base URL"),
    ("--bind-ip",): dict(default=None, help="local source address (e.g. 192.168.255.2)"),
    ("--poll",): dict(type=float, default=0.5),
    ("--timeout",): dict(type=float, default=1800.0, help="per-operation deadline (s)"),
    ("--yes",): dict(action="store_true", help="confirm destructive operations"),
    ("--allow-bootloader",): dict(action="store_true",
                                  help="allow writing the boot chain (bl2/fip/raw/whole-chip)"),
    ("--dry-run",): dict(action="store_true"),
    ("--log",): dict(default=None, help="append JSONL journal here"),
}


def _add_common(p, suppress: bool):
    for names, kw in COMMON.items():
        kw = dict(kw)
        if suppress:
            kw["default"] = argparse.SUPPRESS
        p.add_argument(*names, **kw)


def build_parser():
    ap = argparse.ArgumentParser(prog="xrflash", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_common(ap, suppress=False)
    common = argparse.ArgumentParser(add_help=False)
    _add_common(common, suppress=True)

    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("probe", help="GET /api/device", parents=[common]).set_defaults(fn=cmd_probe)
    sub.add_parser("storage", help="GET /api/storage", parents=[common]).set_defaults(fn=cmd_storage)
    sub.add_parser("task", help="GET /api/task", parents=[common]).set_defaults(fn=cmd_task)

    p = sub.add_parser("identity", help="read the 2 MiB identity area", parents=[common])
    p.add_argument("--out", required=True)
    p.add_argument("--volume", default="factory")
    p.add_argument("--mtd", default="spi-nand0")
    p.add_argument("--offset", type=_num, default=0x400000)
    p.add_argument("--length", type=_num, default=2 * 1024 * 1024)
    p.set_defaults(fn=cmd_identity)

    p = sub.add_parser("backup", help="read one partition or UBI volume", parents=[common])
    p.add_argument("--kind", choices=["mtd", "ubi"], required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--offset", type=_num, default=0)
    p.add_argument("--size", type=_num, default=0)
    p.add_argument("--segment", type=_num, default=1024 * 1024)
    p.add_argument("--out", required=True)
    p.set_defaults(fn=cmd_backup)

    p = sub.add_parser("backup-all", help="read a whole device into a flat image", parents=[common])
    p.add_argument("--layout", required=True)
    p.add_argument("--out", required=True)
    p.set_defaults(fn=cmd_backup_all)

    sub.add_parser("ubi-rebuild", help="recreate the UBI volume set (destructive)", parents=[common]).set_defaults(fn=cmd_ubi_rebuild)

    for name, fn, extra in (
        ("flash-bl2", cmd_flash_bl2, ["--file"]),
        ("flash-uboot", cmd_flash_uboot, ["--file"]),
    ):
        p = sub.add_parser(name, help=f"{name} (boot chain; needs --allow-bootloader)", parents=[common])
        p.add_argument("--file", required=True)
        p.add_argument("--sha256", default=None)
        p.set_defaults(fn=fn)

    p = sub.add_parser("flash-board-data", help="write identity data into a UBI volume", parents=[common])
    p.add_argument("--file", required=True)
    p.add_argument("--volume", default="factory")
    p.add_argument("--sha256", default=None)
    p.set_defaults(fn=cmd_flash_board_data)

    p = sub.add_parser("flash-fit", help="write a FIT sysupgrade image into the fit volume", parents=[common])
    p.add_argument("--file", required=True)
    p.add_argument("--sha256", default=None)
    p.set_defaults(fn=cmd_flash_fit)

    p = sub.add_parser("write-raw", help="128 KiB aligned raw MTD write", parents=[common])
    p.add_argument("--offset", type=_num, required=True)
    p.add_argument("--file", required=True)
    p.set_defaults(fn=cmd_write_raw)

    p = sub.add_parser("restore", help="whole-chip restore (xr_restore v2, boot window last)", parents=[common])
    p.add_argument("--image", required=True)
    p.add_argument("--allow-nonstandard-geometry", action="store_true",
                   help="test only: accept a device whose geometry differs from 512MiB/128KiB/1MiB/2MiB")
    p.set_defaults(fn=cmd_restore)

    sub.add_parser("reset", help="POST operation=reset", parents=[common]).set_defaults(fn=cmd_reset)
    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    if a.cmd in DESTRUCTIVE and not a.dry_run and not a.yes:
        raise SystemExit(f"{a.cmd} is destructive: add --yes (and --allow-bootloader for the boot chain)")
    if a.cmd in BOOT_CHAIN and not a.dry_run and not a.allow_bootloader:
        raise SystemExit(f"{a.cmd} touches the boot chain: add --allow-bootloader")
    c = RecoveryClient(a.host, timeout=30.0, poll=a.poll, bind_ip=a.bind_ip)
    j = Journal(a.log)
    started = time.time()
    try:
        out = a.fn(c, a)
    except (DeviceError, ReceiptMissing) as e:
        j.write({"cmd": a.cmd, "ok": False, "error": f"{type(e).__name__}: {e}"})
        print(json.dumps({"ok": False, "error": str(e), "kind": type(e).__name__}), flush=True)
        return 3
    res = {"ok": True, "cmd": a.cmd, "elapsed_s": round(time.time() - started, 2), **out}
    j.write({"cmd": a.cmd, "ok": True, "result": out})
    print(json.dumps(res, indent=2, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())