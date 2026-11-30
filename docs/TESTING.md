# 测试教程

按 **L1 → L2 → L3 → L4** 顺序做。L1/L2 不需要设备，5 分钟能跑完；L3/L4 需要一台 **XG2010G**。

| 级别 | 需要什么 | 时长 | 验证目标 |
|---|---|---|---|
| **L1 自检** | 一台电脑（Node 或 Python） | 1 分钟 | 代码完整、协议状态机、建包逻辑 |
| **L2 Payload 仿真** | 电脑 + bash（WSL/Git Bash/Linux） | 2 分钟 | 生成的设备脚本行为（**不写 flash**） |
| **L3 真机·刷机模式** | 设备已进刷机模式（`192.168.255.1`） | 20 分钟 | 探测、备份、写入回执、读回校验 |
| **L4 真机·免拆引导** | 设备仍跑原厂系统（`192.168.0.1`） | 30 分钟 | 原厂文件投递通道、引导替换 |

> 约定：下文 `python` 指仓库里 `python/` 目录；`electron` 指 `electron/` 目录。
> 所有"期望输出"都实测过，对不上就停在原地，不要继续往下做。

---

## L1 自检（不需要设备）

### 1.1 Electron 单文件（零依赖）

```bat
cd electron
node XG2010G_Toolkit.js --selftest
```

期望（8 行 ok，最后一行"自检通过"）：

```
  ok   probe 型号/容量
  ok   storage 目录
  ok   写入 BL2 回执
  ok   写入固件回执
  ok   备份 SHA-256
  ok   生成 vendor 包
  ok   布局文件随包分发
  ok   包内含 init 脚本与 runner

自检通过（0 失败）
```

它证明：协议客户端能对接同协议设备、上传/任务/回执/备份租约状态机正确、tar.gz 建包正确。

### 1.2 Electron 界面自检

```bat
npx electron . --check
```

期望一行 JSON：

```
UI-CHECK {"tabs":4,"log":"…界面已就绪","bl2Disabled":true,"gate":"备份门禁：未通过"}
```

`tabs:4` = 四个页签渲染成功；`bl2Disabled:true` = **没备份时写引导按钮是禁用的**（这道门禁必须为 true）。

### 1.3 Python 工具集

```bash
cd python
python -m xrflash.selftest        # 协议客户端 ↔ 内置假设备
python -m xrflash.cli_smoke       # CLI 的 --yes / --allow-bootloader / --dry-run 门禁
python -m xrflash.test_bootstrap  # 建包结构、原厂登录上传、备份接收
python -m xrflash.test_gui        # 会话操作 + 界面门禁（无显示环境会跳过窗口部分）
```

每个都应输出 `0 failure(s)`。

---

## L2 Payload 仿真（不需要设备，但会真的执行设备脚本）

这一层用 shim 的 `mtd`/`fw_setenv`/`nc`/`reboot` 跑一遍**真正会被放到设备上的 `run.sh`**。

### 2.1 先造几个包

```bash
cd python
mkdir -p _t
python -m xrflash.bootstrap_cli build --plan probe  --out _t/probe.tar.gz  --no-reboot
python -m xrflash.bootstrap_cli build --plan vendor --uboot _t/u-boot.bin --out _t/vendor.tar.gz --no-reboot
python -m xrflash.bootstrap_cli build --plan uboot  --uboot _t/u-boot.bin --env bootdelay=1 --out _t/flash.tar.gz --no-reboot
```

`_t/u-boot.bin` 随便放一个 540,672 字节的文件即可（仿真不看内容，只看哈希一致）。

### 2.2 跑五个场景

```bash
bash sh_test.sh _t/probe.tar.gz  probe
bash sh_test.sh _t/flash.tar.gz  flash
bash sh_test.sh _t/vendor.tar.gz vendor
bash sh_test.sh _t/flash.tar.gz  tampered
bash sh_test.sh _t/probe.tar.gz  rerun
```

| 场景 | 期望最后一行 | 它证明了什么 |
|---|---|---|
| `probe` | `RESULT probe: PASS` | 只写探针文件 + 发 `XB1 ping`，**零 flash 写** |
| `flash` | `RESULT flash: PASS` | 哈希校验通过后才 `mtd write`，并执行 `fw_setenv` |
| `vendor` | `RESULT vendor: PASS` | 只把 U-Boot 放到 `/opt/econet/tcboot.bin` + 设 `version=0.1`，**不碰 mtd** |
| `tampered` | `RESULT tampered: PASS` | 镜像被改 → 拒绝写入，打 `verify-failed` 标记 |
| `rerun` | `RESULT rerun: PASS` | 同一个包不会重复执行；换新包（RUN_ID 变）会重新执行 |

`rerun` 这条很重要：它是"第一次探针、第二次正式"能连续做的前提。

Electron 生成的包同样适用：

```bash
cd ../electron
node -e "const{buildBundle}=require('./XG2010G_Toolkit.js');console.log(buildBundle({mode:'probe',out:'_t/js-probe.tar.gz'}).bytes)"
bash ../python/sh_test.sh _t/js-probe.tar.gz probe
```

---

## L3 真机测试：刷机模式（备份 / 刷写 / 恢复）

前提：设备已经能进刷机模式（跑着 Wiro 引导，或你刚做完 L4）。

### 3.1 组网与连通性

1. 网线插设备 **LAN4**，另一头接电脑。
2. 电脑网口设 **192.168.255.2 / 255.255.255.0**（界面「设备」页有网卡助手，可一键设置/恢复 DHCP）。
3. 先不用工具，直接验端口：

```bash
curl http://192.168.255.1/api/device
```

期望类似：

```json
{"model":"Gemtek XG2010G","version":"U-Boot 2026.07-wiro-g…","ubi":true,
 "flash_bytes":536870912,…}
```

**判据**：`model` 含 `XG2010G`、`flash_bytes` 等于 `536870912`。不通就先查网卡地址和防火墙，别急着开工具。

### 3.2 探测

- 界面：填 `http://192.168.255.1` → **连接并探测**；或 CLI `python -m xrflash.cli --host http://192.168.255.1 probe`
- 检查点：
  - 型号 `Gemtek XG2010G`
  - 引导版本以 `U-Boot 2026.07-wiro-` 开头
  - 容量 512 MiB
  - 存储目录里能看到唯一的整片目标 `mtd:spi-nand0`

### 3.3 整片备份（**必做，门禁靠它**）

界面「备份」页 → **整片备份 spi-nand0** → 选一个目录。

期望：

- 进度条走到 100%，耗时约 3–10 分钟（NAND 读取速度决定）
- 生成 `full-YYYYmmdd-HHMMSS.bin`，大小 **512 MiB**
- 界面顶部「备份门禁」变绿：`备份门禁：已通过 (…, xxxxxxxx…)`

独立校验（不要只信界面）：

```bat
certutil -hashfile full-20261130-180000.bin SHA256
```

与界面显示的 SHA-256 逐字符比对。**不一致就地停下**。

> 想按原厂 7 分区布局拼装（缺的分区填 0xFF）就用「按原厂布局拼装」，
> 产物是 `restore-fullflash.bin` + `SHA256.txt` + `backup-info.json`。

### 3.4 第一次写入：写回同一份数据（安全的自证）

目的：在不改变设备内容的前提下验证"上传 → 任务 → 回执 → 读回"整条链路。

1. 用 3.3 的备份，从 `factory` 卷里取出 2 MiB：`python -m xrflash.cli identity --out factory.bin`
2. 界面「刷写」页 → **身份 factory** 选 `factory.bin` → **写入**
3. 期望回执：`Wrote and verified 2097152 bytes in UBI volume 'factory'`
4. 再备份一次 `factory`，SHA-256 必须与写入前相同

**判据**：回执字符串完整 + 读回哈希一致。任何一步没有回执，停下并把日志发出来。

### 3.5 写系统固件（可选）

「刷写」页 → **系统固件** 选 `*-sysupgrade.itb` → 写入。

期望回执：`Firmware written to UBI volume 'fit'; readback CRC <8 位十六进制>`，
随后工具发 `reset`，设备重启，浏览器打开 `http://192.168.1.1` 能进系统。

### 3.6 整片恢复演练（强烈建议做一次）

确认备份可用之后，用 `restore` 把备份写回去，验证"救砖"链路真的能走通。

- 期望：`windows` 数 = **510**（(512 MiB − 2 MiB) / 1 MiB），最后写 2 MiB 引导窗口
- 判据：设备能正常启动；回读阶段没有 `state=3`（不确定）

### 3.7 L3 失败判据（出现任一条就停）

| 现象 | 含义 | 处理 |
|---|---|---|
| `没有拿到下载租约` | 设备不接受备份任务或已有会话 | 重新探测；重启设备后再试 |
| `段长度 … != …` / `段被截断` | 传输被中间设备改写 | 查防火墙/代理，别重试写操作 |
| `Skipping bad block` | 写到坏块，后续数据会整体错位 | **不要重发**，记录偏移，换整片恢复 |
| `缺少回执` | 任务结束但没读到校验串 | 视为"状态未知"，断电前先看日志 |
| 写入超时 | 设备失联 | 等 3 分钟；仍无响应则按救砖流程 |

---

## L4 真机测试：免拆引导（设备仍在跑原厂系统）

> 只在**你自己的设备**上做。这一步会用到原厂固件的配置恢复通道。

### 4.1 组网

1. 网线插 **LAN4**，电脑网口设 **192.168.0.2 / 24**。
2. 浏览器打开 `https://192.168.0.1`，用机身标签上的 **Admin Password** 能登录。

### 4.2 探针：先证明"通道可用"，且不碰 flash

探针包只做两件事：写一个 `probe.txt`，然后向电脑发一条 `XB1 ping`。

**方式 A（秒级，推荐）**：

```bash
cd python
python -m xrflash.bootstrap_cli build --plan probe --out _t/probe.tar.gz
python -m xrflash.bootstrap_cli run --bundle _t/probe.tar.gz --password <标签密码> --listen
```

期望依次出现：

```
[push] logged in, Session-Id=…
{"upload": {"status": 200, "accepted": true, "response": "Success", …}}
[backup] 设备探针已执行（ping）
{"backup": {"ping": true, …}}
```

**方式 B（界面）**：生成探针包 → 勾选「上传前先整片备份」→ 选备份目录 → 上传。
设备会先 ping 再整片回传，等于"探针 + 整片备份"一次做完（3–10 分钟）。

**判据**：收到 ping 或收到完整备份流 ⇒ 原厂通道可用、脚本以 root 执行成功。
**没收到 = 通道不可用**，此时设备没被改动，可以安全重试或换方案。

### 4.3 引导替换

```bash
python -m xrflash.bootstrap_cli build --plan vendor --uboot u-boot.bin --backup \
    --pc-ip 192.168.0.2 --out _t/vendor.tar.gz
python -m xrflash.bootstrap_cli run --bundle _t/vendor.tar.gz --password <标签密码> \
    --backup-dir Backups/$(date +%Y%m%d-%H%M%S)
```

期望：

1. 先完成整片备份（`XB1` 帧逐分区校验，最后 `end`）
2. `上传 HTTP 200 … Success`
3. 设备重启；**再启动一次**时，原厂 `/etc/init.d/bootloader` 擦写 mtd0
4. 设备进入新引导：`curl http://192.168.255.1/api/device` 返回 `U-Boot 2026.07-wiro-*`

### 4.4 L4 失败判据

| 现象 | 含义 | 处理 |
|---|---|---|
| `登录被拒: HTTP 444` | 密码错 | 核对标签，注意大小写/易混字符 |
| `accepted: false`，响应不是 Success | 该固件版本不接受这个恢复接口 | 停下，把响应原文发出来 |
| 上传成功但收不到 ping | 脚本没执行（或设备 ping 不到电脑） | 先 `ping 192.168.0.2`；查 52010 端口/防火墙 |
| 重启后仍是原厂版本 | 版本门槛没触发（`version` env 未生效） | 重新跑一次探针确认 `fw_setenv` 可用 |

---

## 结果记录表（建议每次刷机留档）

| 项 | 值 |
|---|---|
| 日期 / 操作人 | |
| 设备型号 / 固件版本（`cat /etc/version` 或界面） | |
| 引导版本（`/api/device` 的 `version`） | |
| 整片备份路径 + SHA-256 | |
| L4 探针：ping 是否收到 | |
| 引导替换：上传回执 / 重启后版本 | |
| 固件写入：readback CRC | |
| 结论（成功 / 回滚 / 停在哪一步） | |

---

## 常见问题

**Q：`http://192.168.255.1` 打不开？**
电脑网口没加 `192.168.255.2/24`，或者加了但没生效（`ipconfig` 看）。设备只有在刷机模式才监听这个地址。

**Q：`https://192.168.0.1` 提示证书错误？**
正常，原厂是自签证书。工具是"先抓指纹再固定"，首次连接会打印指纹；确认后填进「证书指纹」即可。

**Q：探针收到 ping 了，但备份一直没来？**
设备脚本里 `nc` 连到的是**电脑的** `192.168.0.2:52010`。检查电脑防火墙上这两个端口/IP 是否放行。

**Q：同一个包刷两次没反应？**
设计如此：包里带 RUN_ID，同一个包只会执行一次。要再执行就重新生成一个包（RUN_ID 会变）。

**Q：写入报 `Skipping bad block`？**
设备在跳过坏块，后续数据会错位。**不要重发**，改用整片恢复（`restore`）把备份写回去。

**Q：`restore` 报"几何不符"？**
设备上报的 `device_bytes/erase_bytes/boot_window` 与 512 MiB / 128 KiB / 2 MiB 不一致。不要加 `--allow-nonstandard-geometry` 硬来，先确认真实容量。