# xrflash —— 网络刷机模式客户端（备份 / 刷写 / 整片恢复）

针对"引导器自己提供 HTTP 刷机服务"这一类设备（本仓库的协议来自 XR2010G 的
`/api/device`、`/api/storage`、`/api/task`、`/api/upload`、`/api/download`，
整片恢复另有 `xr_restore` v2）。纯 Python 3、零第三方依赖。

```
xrflash/
  xrflash/proto.py      协议客户端（严格语义：租约、回执、不重试写）
  xrflash/cli.py        命令行
  xrflash/mock.py       假设备（同一套 API，用稀疏文件当 flash）
  xrflash/selftest.py   端到端自测（客户端 ↔ mock）
  xrflash/cli_smoke.py  CLI 自测（含安全开关）
  layouts/xr2010g-stock.json  原厂 7 分区布局
  PROTOCOL.md           线上协议契约（实现你自己的 U-Boot/恢复系统时照这个写）
  PORTING.md            怎么把"免拆"原理搬到别的机型（含本轮固件分析结论）
```

## 能做什么

| 命令 | 说明 | 破坏性 |
|---|---|---|
| `probe` | 读型号/版本/容量/`xr_restore` 能力 | 否 |
| `storage` | 列出可读写的 mtd / ubi 目标 | 否 |
| `identity` | 读 2 MiB 身份数据（优先 UBI `factory`，否则 `spi-nand0@0x400000`） | 否 |
| `backup` | 读一个分区/卷（分段下载 + SHA-256，租约协议） | 否 |
| `backup-all` | 按布局把整片读成一个 `restore-fullflash.bin`（缺的分区填 0xFF） | 否 |
| `ubi-rebuild` | 重建 UBI 卷集合 | **是** |
| `flash-bl2` | 写 `bl2` 分区（引导，`--allow-bootloader`） | **是** |
| `flash-uboot` | 写 `fip` 卷（BL31+U-Boot） | **是** |
| `flash-board-data` | 身份数据写回 UBI 卷 | **是** |
| `flash-fit` | 写 FIT 系统镜像到 `fit` 卷 | **是** |
| `write-raw` | 128 KiB 对齐的裸 NAND 写（坏块即中止） | **是** |
| `restore` | 整片恢复（1 MiB 数据窗口，2 MiB 引导窗口最后写） | **是** |
| `reset` | 重启 | **是** |

默认全是只读；写操作要 `--yes`，动引导链还要 `--allow-bootloader`。
`--dry-run` 只打印计划。

## 快速开始

```bash
cd tmp-xr2010g/xrflash

# 0) 先跑自测（不需要硬件）
python -m xrflash.selftest
python -m xrflash.cli_smoke

# 1) 接上设备、进到刷机模式（192.168.255.1），电脑先加 192.168.255.2/24
python -m xrflash.cli --host http://192.168.255.1 probe
python -m xrflash.cli --host http://192.168.255.1 storage

# 2) 只读备份：身份数据 + 整片
python -m xrflash.cli --host http://192.168.255.1 identity --out dsd.bin
python -m xrflash.cli --host http://192.168.255.1 backup \
    --kind mtd --name spi-nand0 --size 0 --out full-512m.bin
#    或按原厂 7 分区拼装（缺的填 0xFF）
python -m xrflash.cli --host http://192.168.255.1 backup-all \
    --layout layouts/xr2010g-stock.json --out Backups/20261129-stock

# 3) 刷写（每一步都校验设备回执；失败不重试）
python -m xrflash.cli --host http://192.168.255.1 ubi-rebuild --yes
python -m xrflash.cli --host http://192.168.255.1 flash-bl2  --file bl2.bin --yes --allow-bootloader
python -m xrflash.cli --host http://192.168.255.1 flash-uboot --file fip.bin --yes --allow-bootloader
python -m xrflash.cli --host http://192.168.255.1 flash-board-data --file dsd.bin --yes
python -m xrflash.cli --host http://192.168.255.1 flash-fit --file *-sysupgrade.itb --yes
python -m xrflash.cli --host http://192.168.255.1 reset --yes

# 4) 整片恢复（可选；设备必须 advertise xr_restore v2 enabled）
python -m xrflash.cli --host http://192.168.255.1 restore \
    --image Backups/20261129-stock/restore-fullflash.bin --yes --allow-bootloader
```

所有命令输出 JSON，`--log run.jsonl` 追加逐条日志（写操作前会记录文件名与 SHA-256）。

## 安全语义（不是装饰）

* 上传必须拿到 `upload_id` 前进的确认；写任务必须引用当前 upload。
* 任何写任务只提交一次；超时/断链 = "状态未知"，绝不自动重发。
* 设备回执里出现 `Skipping bad block` → 立即中止（继续写会让数据错位）。
* 备份走"租约"：服务端先声明 `download_id/download_size`，逐段下载并校验长度/编码，
  最后必须观察到租约被消费；不完整就丢弃，不做续传。
* 引导窗口（前 2 MiB）单独一个接口、最后写；数据窗口从 2 MiB 开始。
* `restore` 默认只接受 512 MiB / 128 KiB / 1 MiB / 2 MiB 的几何；
  `--allow-nonstandard-geometry` 仅供自测。

## 与这台设备的关系

* 客户端协议与真机一致（字段、状态机、回执字符串都按反编译结果实现），
  所以设备若已在刷机模式，可以直接用。
* **不包含**原厂侧的引导安装载荷（`payload-v10`、`fip` 是加密、按机器绑定下发的）。
  要"从原厂系统一键进刷机模式"，层 A 的载荷必须针对你的机型自己做，见 `PORTING.md`。
* `.itb` 里只有 kernel/fdt/rootfs，**没有 U-Boot**；恢复页在 FIP 里，需要自己的实现。

## 从原厂到开源固件：完整链路（全部本地）

```
原厂系统 ──(admin 密码 + vendor-config 包)──▶ 你的 U-Boot ──(本地客户端)──▶ 你的固件
   ①bootstrap build/push                      ②xrflash flash-fit
```

```bash
# ① 先探针（不写 flash），确认通道成立
python -m xrflash.bootstrap_cli build --plan probe --out probe.tar.gz
python -m xrflash.bootstrap_cli push  --bundle probe.tar.gz --password <标签密码>

# ② 把用户自己的 U-Boot 交给原厂自更新（先整片备份到本机）
python -m xrflash.bootstrap_cli build --plan vendor --uboot u-boot.bin --backup --out boot.tar.gz
python -m xrflash.bootstrap_cli run   --bundle boot.tar.gz --password <标签密码> \
        --backup-dir Backups/$(date +%Y%m%d-%H%M%S)

# ③ 你的 U-Boot 起来后，用客户端写固件
python -m xrflash.cli --host http://192.168.255.1 flash-fit --file *-sysupgrade.itb --yes
```

细节、证据与安全规则见 [BOOTSTRAP.md](BOOTSTRAP.md)；原厂固件分析见
[../stock/ANALYSIS.md](../stock/ANALYSIS.md)。

## 自测覆盖

* 上传/任务/回执：`flash-bl2`、`flash-uboot`、`flash-board-data`、`flash-fit`、`write-raw`
* 备份：UBI 卷、MTD 范围、整片前缀；SHA-256 与内容逐字节比对
* 坏块保护：写入落在坏块上必须中止
* 整片恢复：窗口数、逐窗口双哈希、引导窗口最后、最终 flash 内容与源镜像一致
* 拒绝路径：`xr_restore` 未启用、任务失败、缺回执
* CLI：`--yes` / `--allow-bootloader` / `--dry-run` 门禁、`backup-all` 产物