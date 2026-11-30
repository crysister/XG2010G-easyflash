"""Headless operations layer used by the GUI (and testable without a display)."""
from __future__ import annotations

import json
import os
import tempfile
import time

from . import bootstrap
from .proto import DeviceError, RecoveryClient, ReceiptMissing
from .stockweb import StockClient, StockError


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