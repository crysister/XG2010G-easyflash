# XG2010G 刷机工具箱（XG2010G-easyflash）

面向 **Gemtek XG2010G / EcoNet EN7523（Airoha AN7581）** 的本地刷机工具：
备份、刷写、整片恢复，以及"不拆机、不接 TTL"的引导替换。

- 单文件 Electron 客户端（`electron/XG2010G_Toolkit.js`，72 KB，零 npm 依赖）
- 单文件 Python/Tk 客户端（`python/XG2010G_Toolkit.pyw`）
- 全部本地：不访问任何服务器，不需要授权码

![界面](docs/screenshot.png)

## 能力

| 功能 | 说明 |
|---|---|
| 探测 | `GET /api/device`、`/api/storage`，显示型号 / 引导版本 / 容量 / 整片恢复能力 |
| 备份 | 分区、UBI 卷、整片（约 512 MiB）；走设备的"下载租约"协议，逐段校验长度与 SHA-256 |
| 拼装 | 按原厂 7 分区布局拼出 `restore-fullflash.bin`（取不到的分区填 0xFF） |
| 刷写 | `flash-bl2`、`flash-uboot`、`flash-board-data`、`flash-fit`、128 KiB 对齐裸写 |
| 恢复 | 整片恢复（`xr_restore` v2）：1 MiB 数据窗口逐窗双哈希，2 MiB 引导窗口**最后**写 |
| 免拆引导 | 给仍在跑原厂系统的机器生成并上传 vendor-config 包（详见 [docs/BOOTSTRAP.md](docs/BOOTSTRAP.md)） |

**硬门禁**：没有完成整片备份，界面禁用 BL2 / U-Boot FIP / 裸写 / 整片恢复；任何写任务必须拿到设备回执，
出现 `Skipping bad block` 立即中止且不自动重试。

## 快速开始

### 方式一：Electron（推荐）

```bat
cd electron
npm i
npx electron .
```

打成单文件 exe：

```bat
npm i -D electron-builder
npx electron-builder --win portable --x64
```

> 未做代码签名，SmartScreen 会提示"未知发布者"；正式分发请配置 `CSC_LINK`/`CSC_KEY_PASSWORD` 后重打。

### 方式二：Python/Tk 单文件

```bat
python python\XG2010G_Toolkit.pyw
python python\XG2010G_Toolkit.pyw --selftest    :: 不需要硬件
```

或打成 exe：`pyinstaller --onefile --noconsole python\XG2010G_Toolkit.pyw`

### 方式三：命令行

```bash
cd python
python -m xrflash.bootstrap_cli build --plan probe --out probe.tar.gz
python -m xrflash.bootstrap_cli push  --bundle probe.tar.gz --password <机身标签密码>
python -m xrflash.cli --host http://192.168.255.1 probe
python -m xrflash.cli --host http://192.168.255.1 backup --kind mtd --name spi-nand0 --size 0 --out full.bin
```

## 设备与固件的事实（来自实机 dump）

| 项 | 值 |
|---|---|
| 型号 | `Gemtek XG2010G`（固件标识 `XG2010G_fw_1.0.0.13`） |
| SoC / 系统 | EcoNet EN7523 / Airoha AN7581，OpenWrt 21.02.1，内核 5.4.55 |
| NAND | 512 MiB（2 KiB 页 + 128 B OOB） |
| 分区 | `bootloader 0+2M`、`uenv 2M+2M`、`dsd 4M+2M`、`tclinux 6M+64M`、`tclinux_slave 70M+64M`、`system 134M+256M`、`rootfs_data 390M+8M`、`art` |
| 原厂页面 | `https://192.168.0.1`（电脑 `192.168.0.2/24`） |
| 刷机模式 | `http://192.168.255.1`（电脑 `192.168.255.2/24`） |

详细分析见 [docs/STOCK-ANALYSIS.md](docs/STOCK-ANALYSIS.md)。

## 免拆引导的原理（简述）

原厂固件里有两个现成机制：

1. `/sbin/sysupgrade -r` 的实现是 `tar -C / -xzf`——root 解包、无路径白名单，
   所以一个 vendor-config 压缩包等于"任意 root 文件写"；
2. `/etc/init.d/bootloader` 会在 `fw_printenv version` 低于 1.7 时
   `flash_erase mtd0` + `nandwrite /opt/econet/tcboot.bin`——原厂自己的引导自更新。

工具只做两件事：把用户的 U-Boot 放到 `/opt/econet/tcboot.bin`，把 env `version` 改成 0.1；
**真正的 mtd0 擦写由原厂脚本在下次启动完成**，工具不直接写引导。
完整流程、安全阀与限制见 [docs/BOOTSTRAP.md](docs/BOOTSTRAP.md)。

## 仓库结构

```
electron/   单文件 Electron 客户端 + 打包配置 + 布局
python/     xrflash 包（协议客户端 / 原厂客户端 / 建包 / 备份监听 / GUI）、单文件构建脚本、测试
docs/       协议契约、免拆引导、移植方法、固件分析、界面截图
```

## 文档

| 文档 | 内容 |
|---|---|
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | 刷机模式线上协议（含 `xr_restore` v2 状态机），实现自己的引导时照这个写 |
| [docs/BOOTSTRAP.md](docs/BOOTSTRAP.md) | 免拆引导：三命令流程、包结构、安全规则、限制 |
| [docs/PORTING.md](docs/PORTING.md) | 把这套原理搬到别的机型：三层模型、反查清单、验证顺序 |
| [docs/STOCK-ANALYSIS.md](docs/STOCK-ANALYSIS.md) | 原厂 512 MiB dump 的结构、分区、AXON 中间件、升级链 |
| [docs/TESTING.md](docs/TESTING.md) | 测试教程：L1 自检 / L2 payload 仿真 / L3 真机刷机模式 / L4 免真机免拆引导 |

## 测试

```bash
cd python
python -m xrflash.selftest          # 协议客户端 ↔ 内置假设备
python -m xrflash.cli_smoke         # CLI 门禁
python -m xrflash.test_bootstrap    # 建包 / 原厂客户端 / 备份监听
python -m xrflash.test_gui          # 会话操作 + 界面门禁
bash sh_test.sh dist/probe.tar.gz probe   # 生成的 payload 在假 mtd 上的行为
```

```bat
cd electron
node XG2010G_Toolkit.js --selftest   :: 7 项自检
npx electron . --check               :: 界面脚本自检
```

## 边界与免责

- 仅用于**自己拥有或明确授权**的设备。刷机有变砖风险，后果自负。
- 本仓库不包含、也不绕过任何第三方的授权/加密资产；免拆引导只使用原厂固件自身的公开机制。
- 不包含厂商固件与整片 dump；`docs/STOCK-ANALYSIS.md` 只记录结构结论。
- 未附 License（默认保留所有权利）；如需开源请自行添加 `LICENSE`。
