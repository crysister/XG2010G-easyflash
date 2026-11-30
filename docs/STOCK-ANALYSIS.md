# 原厂固件分析（W25N04KV 全片 dump）

样本：`W25N04KV(ECC_DIS)@WSON8_20260821_233409.BIN`，570,425,344 字节
= **262,144 页 × (2,048 主区 + 128 OOB)**，即带 OOB 的裸 NAND 读（ECC 未解码）。
剥掉 OOB 后主区 **536,870,912 字节 = 512 MiB** → `stock-main.bin`。

> 注意：两个固件槽内容相同，但 **slot0 的 squashfs 有个别坏块**（`unsquashfs` 在
> `lib/libpthread-2.33.so`、`usr/sbin/axon_platform_manager` 处失败）。**slot1
> （0x4966940）完整**，本分析用 slot1。

## 1. 平台

| 项 | 值 | 证据 |
|---|---|---|
| SoC | EcoNet **EN7523 / AN7581**（4× Cortex-A53） | U-Boot env `board=an7581_evb`, `soc=en7523`；DTS `compatible="econet,..."` |
| 固件 | `XG2010G_fw_1.0.0.13`，OpenWrt **21.02.1** r16325 | `/etc/version`, `/etc/openwrt_release` |
| 内核 | 5.4.55（`DISTRIB_TARGET=airoha/en7581`） | `openwrt_release`, `vermagic` |
| Web | lighttpd + **FastCGI**（socket `/tmp/fcgi`） | `etc/lighttpd/conf.axon.d/axon-ui.conf` |
| 中间件 | **AXON platform manager**（18,251,448 B，ARM64，stripped） | `usr/sbin/axon_platform_manager` |
| 签名升级 | `secureupgrade.ko` + `/dev/secure_upgrade` | 固件升级走签名校验；配置恢复不走 |

## 2. 真实分区表（来自 tclinux 内 FIT 的 DTS，权威）

`stock-fdt.dts` → `partition@1fa10000/partitions`：

| mtd | label | 偏移 | 大小 | 说明 |
|---|---|---|---|---|
| 0 | bootloader | 0x000000 | 0x200000 | 2 MiB，BL2+U-Boot（`opt/econet/tcboot.bin` 540,672 B 会写到这里） |
| 1 | uenv | 0x200000 | 0x200000 | 2 MiB，**活动环境**在 0x200000（`/etc/fw_env.config: /dev/mtd1 0x0 0x4000 0x40000 0x1`） |
| 2 | dsd | 0x400000 | 0x200000 | 2 MiB，设备身份（MAC/序列号/校准） |
| 3 | tclinux | 0x600000 | 0x4000000 | 64 MiB，当前系统（ECNT 头 + FIT） |
| 4 | tclinux_slave | 0x4600000 | 0x4000000 | 64 MiB，A/B 备用槽（本 dump 中与槽 0 相同） |
| 5 | system | 0x8600000 | 0x10000000 | 256 MiB，UBI |
| 6 | rootfs_data | 0x18600000 | 0x800000 | 8 MiB，**持久 overlay** |
| 7 | art | 0x1bd00000 | 0x300000 | 3 MiB |

`chosen.bootargs = "root=/dev/mtdblock3 ro console=ttyS0,115200n8 earlycon init=/sbin/init"`

## 3. 引导链

* 0x80000 处还有一份**旧/内置 env**（`board=en7523_evb`, `bootcmd=flash imgread c0000 2048;bootm`）；
  活动 env 在 0x200000（`board_name=an7581_evb`, `bootcmd=flash imgread 2048;bootm`）。
* 每个系统槽：`0x600000` 起 ECNT 头 `01 00 64 aa 78 56 34 12`，`+0x2100` 是 FIT
  （totalsize 33,312,139），FIT 内三张图都是 **inline data**：
  `fdt@1` 13,739 B / `kernel@1` 3,543,070 B（lzma）/ `filesystem@1` 29,753,344 B（xz squashfs）。
* 内核 cmdline 里没有 `ubi.mtd=`；`system` 分区是 UBI（`UBI#` 每 128 KiB 一个），
  overlay 是独立的 `rootfs_data`（mtd6）。

## 4. 关键发现：原厂自带「引导自更新」

`/etc/init.d/bootloader`（START=96）：

```sh
new_version="1.7"
...
perform_update() {
	flash_erase -q /dev/mtd0 0 0
	nandwrite -q /dev/mtd0 /opt/econet/tcboot.bin
	fw_setenv version ${new_version}
	[ -f /etc/init.d/uenv_update ] || reboot
}
start() {   # 当 fw_printenv -n version 低于 1.7 时调用 perform_update
```

含义：**只要把 `/opt/econet/tcboot.bin` 放上去，并把 env `version` 改成低于 1.7，
下一次启动由原厂脚本自己擦写 mtd0**。这是一条完全不需要我们碰 flash 的引导替换路径
（`/opt/econet` 在可写 overlay 上）。

## 5. 关键发现：配置恢复 = 任意 root 文件写

* FastCGI 分发：`/cgi/cgi_action|cgi_set|cgi_get|...` → `/tmp/fcgi`（`axon_platform_manager`）。
* 二进制里存在 `GreenWave::LuiCgiSetConfigRestoreRequestHandler`（multipart 上传、
  `allDataFound`、`processRebootAction`）、`Lui.ConfigRestore`、
  `Object=Device.X_AXON_Upgrade.Upgrade.4&Operation=Modify&State=UPG_REQ&FileType=VENDOR_CFG`
  以及 `/tmp/backup.tar.gz`、`/etc/configBackup.sh`。
* 原厂 `/sbin/sysupgrade -r <file>` 的实现（脚本原文）：

```sh
if [ -n "$CONF_RESTORE" ]; then
	...
	echo "Restoring config files..." >> $LOG
	tar -C / -x${TAR_V}zf "$CONF_RESTORE"
	exit $RC
fi
```

→ 以 root 解包到 `/`，**没有路径白名单**。因此一个 VENDOR_CFG 压缩包 = 任意文件写。
配合第 4 节的"引导自更新"，写入 `/opt/econet/tcboot.bin` + 设 `version` 即可完成
引导替换，**不需要我们直接写 flash**。

## 6. 设备上可用的工具

`mtd`、`nandwrite`、`flash_erase`、`fw_printenv`/`fw_setenv`、`ubiattach/ubimkvol/ubiupdatevol/ubiformat`、
`nc`、`sha256sum`、`dd`、`jsonfilter`、`uclient`… 都在 rootfs 里，payload 脚本可直接用。

## 7. 风险与边界

* `nandwrite`/`mtd write` 遇到坏块会**跳过**，导致后续块整体错位 → 本工具在写前用
  `dmesg` 的坏块记录做拦截、写后按字节读回比对，不匹配就不重启。
* 配置恢复通道是原厂功能，但被用来投递文件；只应对**自己拥有**的设备使用。
* 固件升级（`FileType=FIRMWARE`）走 `secureupgrade`/`/dev/secure_upgrade` 签名校验，
  不能用来刷第三方镜像；第三方引导/固件请走"替换引导 + 引导自己的网络刷机"。

## 8. 产物

| 文件 | 内容 |
|---|---|
| `stock-main.bin` | 剥 OOB 的 512 MiB 主区 |
| `rootfs-966940.sqsh` / `rootfs-4966940.sqsh` | 两个槽的 squashfs（前者有坏块） |
| `rootfs7z/` | slot1 解包出的 rootfs（7z 容忍坏块，3,223 个文件） |
| `stock-fdt.dtb` / `stock-fdt.dts` | 系统 FIT 里的设备树（分区表来源） |
| `x/` | 单独取出的关键脚本（sysupgrade、platform.sh、configBackup.sh…） |