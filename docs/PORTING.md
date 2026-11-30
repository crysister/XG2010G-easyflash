# 把这套「免拆」原理搬到别的设备上

先说清楚可复用的到底是哪一层，否则很容易把"某个厂商的 payload"当成"原理"。

## 0. 三层模型

| 层 | 内容 | 可复用性 |
|---|---|---|
| **A. 引导层（Bootstrap）** | 在**原厂系统运行中**拿到 root 级执行，写掉 BL2/U-Boot 或写入一个恢复系统，然后重启 | **原理可复用，实现必须逐机型做**。它依赖原厂固件里某个"导入/恢复/升级"入口，是设备特定的 |
| **B. 刷机服务层（Flash mode）** | 引导层起来后，设备在一个固定 IP 上暴露 JSON REST：发现/上传/任务/下载/物理窗口 | **完全可复用**，`PROTOCOL.md` 就是契约，`xrflash` 是参考客户端 |
| **C. 镜像与布局层（Image）** | 分区/flash 布局、UBI 卷名、FIT 校验与 metadata、bootargs | 可复用**方法**，参数按你的板子改 |

`xrflash` 覆盖 B + C 的客户端侧，并提供 A 的**安全验证流程**（先只读、再写、每步回读）。

---

## 1. 层 A：怎么在"不拆机、不接 TTL"的前提下拿到第一次写盘

按风险从低到高，先排查前三项，能不写 flash 就不写：

1. **原厂 U-Boot/固件自带的恢复能力**
   - 串口/网口 fastboot、`tftp`/`bootp`、USB `ums`/`rndis`、厂商 recovery 页（很多 Airoha/Realtek/MTK CPE 的 U-Boot 里就有）。
   - 只要 BootROM 或 U-Boot 能收一个镜像，A 层根本不需要"漏洞"。
2. **BootROM 级恢复（= 你说的 TTL 路线的近亲）**
   - Airoha AN7581 这一代 BootROM 支持 UART "X mode" + XMODEM 上传 BL2/FIP。这条路径**最稳**（原厂砖也能救），只是需要一根串口线。
   - 存在的价值：它给出"永不变砖"的兜底，是做层 A 实验前应该先打通的东西。
3. **原厂 Web/TR-069/本地服务的文件导入面**（本案例走的就是这条）
   - 典型入口：配置备份/恢复、厂商配置导入（`VENDOR_CFG`）、固件升级、诊断工具（ping/traceroute/nslookup 拼命令）、日志导出、测速/iperf、USB 升级、`dlna`/`upnp` 插件、`cgi`/`lua` 处理函数。
   - 判定它是否"能执行"的最快方法：**做一个只读探针**，让设备读 `/proc/mtd`、`id`、`uname -a`，然后把结果通过 TCP 回传到你的电脑（本案例的 `XB1` 通道就是这个套路）。只读探针不会改动 flash，失败也只是"没反应"。
   - 只有只读探针稳定通过，才考虑写引导。

### 反查原厂固件时的具体清单

拿到原厂固件（厂商升级包 / 设备上 `mtd` 全片 dump / 官方恢复镜像）后，重点看：

```
/etc/scripts/*            # 升级/恢复脚本，最常见 system()/mtd write
/usr/lib/lua/luci|/www/cgi-bin/*   # CGI 处理，找 os.execute / io.popen
/sbin|/usr/sbin 里名字含 upgrade/restore/config/backup/tr069/vendor 的二进制
TR-069/CWMP 的 Download / VendorConfig 处理
uci 的 import/restore 路径（tar 解包是否校验、是否允许 ../）
```

用 `strings -n 6` + `grep -E 'system\(|popen|mtd write|fw_setenv|ubiupdatevol|nvram set'` 先粗筛，再对可疑函数做反编译（IDA/Ghidra 都行）。

### 写引导时的硬性安全条件

- 全片备份已完成并**离线校验过 SHA-256**（`xrflash backup --kind mtd --name spi-nand0`）。
- 你有一个**不依赖 flash 内容**的兜底（BootROM UART/USB、SPI 夹具或可换的引导分区）。
- 先写"可回退"的部分（例如只写一个非活动槽/恢复系统），不要第一次就动唯一的 BL2。
- 每一步都要求设备回读并比对 hash/CRC；任何"没有回执"都当作失败并停下。

> 我不提供、也不会帮你绕过这家厂商的授权/加密（`payload-v10`、`fip` 是按机器绑定 + AES-GCM 加密下发的）。上面的流程是让你**用自己的引导和固件**完成同样的事；他的 payload 只能当行为参考。

---

## 2. 层 B：在你的设备上实现"刷机服务"

有两种实现，第二种通常省事得多：

### 方案 1（推荐）：一个恢复 initramfs 提供同一套 API

不必改 U-Boot。只要你的引导能起一个最小 Linux（initramfs），里面跑一个几十行的 HTTP 服务即可：

- 需要的能力：`/dev/mtd*` 读写、`ubiattach/ubimkvol/ubiupdatevol`、`sha256sum`、`crc32`、`reboot`。
- 建议**照抄 `PROTOCOL.md` 的语义**，尤其是：
  - 任务 id 单调 +1、`busy/state/phase` 三态；
  - 上传先落 staging，再做写入；写后**必须回读**并给出 `... verified ...` 回执；
  - 备份先建"租约"再分段下载（避免客户端猜范围）；
  - 引导窗口单独一个接口，且**最后**写；
  - 坏块策略要么明确拒绝（`Skipping bad block` → 客户端中止），要么暴露"物理窗口恢复"模式。
- 优点：可以用 Python/C/BusyBox 写，调试成本远低于在 U-Boot 里写 TCP/HTTP；镜像格式、分区表、UBI 都由内核处理。

### 方案 2：在 U-Boot 里加一个极小的 HTTP 服务

- 需要 U-Boot 自带的 `NET`/`TCP`/`HTTP`（或 `fastboot`），并且**不能**在服务期间解析/挂载要被覆盖的分区。
- 关键约束：U-Boot 里没有文件系统，上传要么进 RAM（≤ 可用 DRAM），要么直接流式写 NAND（需自己处理坏块）。
- 若只想"能刷"，优先考虑 U-Boot 现成的 `fastboot`（`fastboot flash <part>`）+ 主机端 `fastboot` 工具，而不是自造 REST。

---

## 3. 层 C：镜像与布局（用这块板子的真实参数举例）

从 `*-sysupgrade.itb` 里解出的 DTS 直接给出了目标契约（`itb/fdt-1.dts`）：

```
model     = "Wiro XR2010G (Gemtek XG2010G)"
compatible= "wiro,xr2010g", "airoha,an7581", "airoha,en7581"   (4x Cortex-A53)

chosen:  bootargs = "console=ttyS0,115200 earlycon"
         bootargs-append = " ubi.fm_autoconvert=1"
         rootdisk = <&ubi-volume-fit>

nand@0 (winbond,w25n04kv, spi-nand):
  partition@0      label="bl2"  reg=<0x0 0x20000>        (128 KiB, read-only)
  partition@20000  label="ubi"  reg=<0x20000 0x1ffe0000> (linux,ubi)
     volumes: fip, ubootenv, ubootenv2, factory, fit
        factory: fixed-layout nvmem → pon-serial@0xd2, pon-mac@0x6c, lan-mac@0x86, calibration@0x12000
```

FIT 本体（`itb/fit_nodes.json`）：

| image | 内容 | 说明 |
|---|---|---|
| `kernel-1` | `ARM64 OpenWrt Linux-6.18.53`，gzip，5.9 MB | `type=kernel`, `os=linux`, `arch=arm64` |
| `fdt-1` | 设备树，31 KB | `type=flat_dt` |
| `rootfs-1` | squashfs（xz），154 MB | `type=filesystem`，作为 `loadables` |

`configurations/config-1`：`kernel=kernel-1, fdt=fdt-1, loadables=rootfs-1`。

rootfs 里的 `lib/upgrade/platform.sh` 还把"空 fit 卷 → 进 Web Recovery"写成了正式策略：

> on mismatch the fit volume is emptied so U-Boot boots straight into Web Recovery

也就是说：**引导层的恢复页必须自己实现**，它不是镜像的一部分（`.itb` 里没有 U-Boot，这点已确认）。

### 你的移植清单

1. 定 flash 布局：`bl2`（≤128 KiB）+ `ubi`（其余）。若你的 SoC 需要更大的 BL2，改 `partition@0` 的 size 并同步引导代码。
2. 建 UBI 卷：`fip`（放 BL31+U-Boot FIP）、`ubootenv`/`ubootenv2`（冗余 env）、`factory`（身份数据，含 MAC/serial 的 nvmem 布局）、`fit`（系统镜像）。
3. 引导逻辑：BL2 → 从 `fip` 卷加载 FIP → U-Boot 读 env → 从 `ubi:fit` 载入 FIT → 启动内核；`fit` 为空/校验失败 → 进恢复服务。
4. FIT 元数据：`fwtool` 风格的 `supported_devices` + `compat_version`，并且**引导器和用户态都校验**（双重校验，避免"刷错板"）。
5. 身份数据只搬家不重写：从原厂 `dsd` 2 MiB 原样写入 `factory`，写完读回比对 SHA-256。

---

## 4. 验证顺序（照这个顺序做，不要跳）

1. `python -m xrflash.selftest` —— 客户端/协议自测（mock，不碰硬件）。
2. 真机**只读**：`xrflash probe` / `storage` / `identity` / `backup`。
3. 拿备份在本地拼一个 512 MiB 镜像并核对 SHA-256。
4. 写非引导分区（`flash-board-data` 或 `write-raw` 到非引导区），读回比对。
5. 写 `fip`（`flash-uboot`），确认还能起。
6. 写 `bl2`（`flash-bl2`）—— 这一步之后必须有兜底手段。
7. 写系统（`flash-fit`），重启验证 `http://192.168.1.1`。
8. 全片恢复演练一次（`restore`），确认备份真的能用。

## 5. 边界

- 只对你**拥有/被授权**的设备做这件事；不要把这套东西做成对陌生设备的批量利用工具。
- 层 A 的"文件导入执行"本质上是在用原厂固件的一个能力缺陷。公开披露或批量利用前请先联系厂商。
- 层 B/C 没有这个问题：它们跑在**你自己的**引导和固件上。