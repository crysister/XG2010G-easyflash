#!/usr/bin/env python3
"""Local bootstrap CLI: build a vendor-config bundle, push it, receive backups.

  python -m xrflash.bootstrap build --plan probe  --out probe.tar.gz
  python -m xrflash.bootstrap build --plan uboot  --uboot u-boot.bin --out boot.tar.gz --backup
  python -m xrflash.bootstrap push  --bundle boot.tar.gz --password LABELPWD
  python -m xrflash.bootstrap run   --bundle boot.tar.gz --password LABELPWD --backup-dir Backups/1
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time

from . import bootstrap
from .stockweb import StockClient, StockError


def _sha(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def load_plan_file(path):
    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    base = os.path.dirname(os.path.abspath(path))
    images, entries = [], []
    for im in doc.get("images", []):
        p = im["file"]
        if not os.path.isabs(p):
            p = os.path.join(base, p)
        images.append(p)
        entries.append({"image": os.path.basename(p), "target": im["target"],
                        "mode": im.get("mode", "partition"),
                        "offset": int(im.get("offset", 0)),
                        "sha256": _sha(p)})
    env = [(e["key"], e["value"]) for e in doc.get("env", [])]
    return bootstrap.Plan(
        mode=doc.get("mode", "probe"), entries=entries, env=env,
        backup=bool(doc.get("backup", False)),
        reboot=bool(doc.get("reboot", True)),
        pc_ip=doc.get("pc_ip", "192.168.0.2"),
        pc_port=int(doc.get("pc_port", 52010)),
        note=doc.get("note", "")), images


def _env_pairs(items):
    out = []
    for it in items or []:
        if "=" not in it:
            raise SystemExit(f"--env expects KEY=VALUE, got {it!r}")
        k, v = it.split("=", 1)
        out.append((k, v))
    return out


def cmd_build(a):
    if a.plan == "custom":
        if not a.plan_file:
            raise SystemExit("--plan custom needs --plan-file")
        plan, images = load_plan_file(a.plan_file)
    elif a.plan == "probe":
        plan, images = bootstrap.Plan(mode="probe", env=_env_pairs(a.env), backup=a.backup,
                                      reboot=not a.no_reboot,
                                      pc_ip=a.pc_ip, pc_port=a.pc_port), []
    elif a.plan == "vendor":
        if not a.uboot:
            raise SystemExit("--plan vendor needs --uboot <file>")
        entries = [{"image": os.path.basename(a.uboot),
                    "target": "/opt/econet/tcboot.bin", "mode": "file",
                    "offset": 0, "sha256": _sha(a.uboot)}]
        env = [("version", "0.1")] + _env_pairs(a.env)
        plan, images = bootstrap.Plan(mode="flash", entries=entries, env=env, backup=a.backup,
                                      reboot=not a.no_reboot, pc_ip=a.pc_ip, pc_port=a.pc_port,
                                      note="stock init.d/bootloader writes mtd0 from this file"), [a.uboot]
    elif a.plan == "uboot":
        if not a.uboot:
            raise SystemExit("--plan uboot needs --uboot <file>")
        entries = [{"image": os.path.basename(a.uboot), "target": a.uboot_target,
                    "mode": "partition", "offset": 0, "sha256": _sha(a.uboot)}]
        images = [a.uboot]
        if a.firmware:
            entries.append({"image": os.path.basename(a.firmware), "target": a.firmware_target,
                            "mode": "partition", "offset": 0, "sha256": _sha(a.firmware)})
            images.append(a.firmware)
        plan = bootstrap.Plan(mode="flash", entries=entries, env=_env_pairs(a.env),
                              backup=a.backup, reboot=not a.no_reboot,
                              pc_ip=a.pc_ip, pc_port=a.pc_port)
    else:
        raise SystemExit("unknown plan")

    res = bootstrap.build(plan, images, a.out)
    if res["bytes"] > 16 * 1024 * 1024:
        print(f"WARNING: bundle is {res['bytes']//1024//1024} MiB; many stock web "
              f"servers reject large config uploads. Prefer writing the firmware "
              f"over the flash-mode API instead of inside this bundle.", flush=True)
    print(json.dumps(res, indent=2))
    return 0


def _start_listener(a):
    if not a.backup_dir:
        return None, None
    box = {}

    def run():
        try:
            box["result"] = bootstrap.serve_backup(
                a.backup_dir, port=a.port, expect_ip=a.expect_ip,
                timeout=a.listen_timeout, log=lambda s: print(s, flush=True))
        except Exception as e:  # noqa: BLE001
            box["error"] = str(e)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    time.sleep(0.5)
    return t, box


def do_push(a):
    c = StockClient(host=a.host, port=a.port_http, tls=not a.http,
                    source_ip=a.source_ip, pin=a.pin, log=print)
    probe = c.probe()
    print(json.dumps({"probe": probe}, indent=2), flush=True)
    if a.print_pin:
        return 0
    c.login(a.password)
    print(f"[push] logged in, Session-Id={c.session[:8]}...", flush=True)
    up = c.upload_vendor_config(a.bundle)
    print(json.dumps({"upload": up}, indent=2), flush=True)
    if not up["accepted"] and not a.force:
        raise SystemExit("device did not accept the bundle; add --force to push the reboot anyway")
    if a.reboot:
        try:
            print("[push] reboot:", c.reboot(), flush=True)
        except StockError as e:
            print("[push] reboot not confirmed:", e, flush=True)
    return 0


def cmd_run(a):
    t, box = _start_listener(a)
    try:
        do_push(a)
    except BaseException:
        raise
    if t:
        print("[run] waiting for the device to stream its backup...", flush=True)
        t.join(timeout=a.listen_timeout)
        if "result" in box:
            print(json.dumps({"backup": box["result"]}, indent=2))
        elif "error" in box:
            print(json.dumps({"backup_error": box["error"]}, indent=2))
            return 2
        else:
            print(json.dumps({"backup_error": "timed out"}, indent=2))
            return 2
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="xrflash.bootstrap", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="build the vendor-config bundle")
    b.add_argument("--plan", choices=["probe", "vendor", "uboot", "custom"], default="probe")
    b.add_argument("--plan-file")
    b.add_argument("--uboot")
    b.add_argument("--uboot-target", default="bootloader")
    b.add_argument("--firmware")
    b.add_argument("--firmware-target", default="tclinux")
    b.add_argument("--pc-ip", default="192.168.0.2", help="IP the device streams backups to")
    b.add_argument("--pc-port", type=int, default=52010)
    b.add_argument("--backup", action="store_true", help="stream all MTDs to the PC first")
    b.add_argument("--no-reboot", action="store_true")
    b.add_argument("--env", action="append", default=[],
                   help="KEY=VALUE written with fw_setenv after the images (repeatable)")
    b.add_argument("--out", required=True)
    b.set_defaults(fn=cmd_build)

    push = sub.add_parser("push", help="upload the bundle to the stock web UI")
    push.add_argument("--bundle", required=True)
    push.add_argument("--password", required=True)
    push.add_argument("--host", default="192.168.0.1")
    push.add_argument("--port", dest="port_http", type=int, default=443)
    push.add_argument("--http", action="store_true", help="plain HTTP (test only)")
    push.add_argument("--pin", help="expected TLS certificate sha256")
    push.add_argument("--print-pin", action="store_true", help="only capture the certificate")
    push.add_argument("--source-ip")
    push.add_argument("--no-reboot", dest="reboot", action="store_false")
    push.add_argument("--force", action="store_true")
    push.set_defaults(fn=do_push)

    run = sub.add_parser("run", help="listen for the backup, then push")
    run.add_argument("--bundle", required=True)
    run.add_argument("--password", required=True)
    run.add_argument("--host", default="192.168.0.1")
    run.add_argument("--port", dest="port_http", type=int, default=443)
    run.add_argument("--http", action="store_true")
    run.add_argument("--pin")
    run.add_argument("--print-pin", action="store_true")
    run.add_argument("--source-ip")
    run.add_argument("--no-reboot", dest="reboot", action="store_false")
    run.add_argument("--force", action="store_true")
    run.add_argument("--backup-dir")
    run.add_argument("--listen", action="store_true",
                     help="即使不备份也开监听，用于接收探针 ping")
    run.add_argument("--port-listen", dest="port_http", type=int, default=443)
    run.add_argument("--listen-port", dest="port", type=int, default=52010)
    run.add_argument("--expect-ip", default="192.168.0.1")
    run.add_argument("--listen-timeout", type=float, default=1800.0)
    run.set_defaults(fn=cmd_run)

    ls = sub.add_parser("listen", help="only receive a backup stream")
    ls.add_argument("--out", required=True)
    ls.add_argument("--port", type=int, default=52010)
    ls.add_argument("--expect-ip", default="192.168.0.1")
    ls.add_argument("--timeout", type=float, default=3600.0)
    ls.set_defaults(fn=lambda a: print(json.dumps(
        bootstrap.serve_backup(a.out, port=a.port, expect_ip=a.expect_ip, timeout=a.timeout))))
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if a.cmd in ("push", "run") and not a.password:
        raise SystemExit("--password is required")
    if a.cmd == "run" and a.backup_dir and a.port == a.port_http:
        raise SystemExit("--listen-port and --port must differ")
    return a.fn(a) or 0


if __name__ == "__main__":
    raise SystemExit(main())
