#!/usr/bin/env python3
"""XR2010G 刷机工具箱（真机版）—— Tkinter 图形界面，全部本地运行。

页签：
  设备     连接刷机模式（http://192.168.255.1），网卡助手，查看型号/存储目录
  备份     分区/身份数据/整片备份，按原厂布局拼装 restore-fullflash.bin
  刷写     bl2 / fip / factory / fit / 裸写 / 整片恢复
  免拆引导  给仍在跑原厂系统的机器生成并上传 vendor-config 包（含 PC 端备份监听）

硬门禁：没有完成整片备份（spi-nand0 全片，或按布局拼装），写引导链/裸写/整片恢复
的按钮保持禁用。

启动： python -m xrflash.guiapp
"""
from __future__ import annotations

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

from . import bootstrap, netutil
from .guimodel import Session

APP_TITLE = "XR2010G 刷机工具箱"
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
        ttk.Label(head, text="XR2010G 刷机工具箱", style="H1.TLabel").pack(side="left")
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
    ap = argparse.ArgumentParser(description="XR2010G 刷机工具箱（真机版）")
    ap.add_argument("--geometry", default="1100x800")
    a = ap.parse_args(argv)
    root = Tk()
    root.geometry(a.geometry)
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())