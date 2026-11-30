# 免拆引导：一条纯本地的链路

目标：让用户用自己的 **U-Boot** 和 **固件**，在一台还在跑原厂系统的 XR2010G 上，
不拆机、不接 TTL、不依赖任何服务器完成第一次刷写。

整条链路只有三件事：

```
① build  ：把 <你的 U-Boot> 打成原厂认得的 vendor-config 压缩包（本地）
② push   ：用机身标签上的 Admin Password 登录原厂页面，上传这个包（本地）
③ 设备自举：原厂自己的启动脚本把包里的文件放好，并在下一次启动完成引导替换
```

备份也是本地的：设备的 root 权限脚本通过 TCP 把每个 mtd 直接流到你的电脑
（`listen` 子命令），不经过任何云端。

---

## 1. 为什么这条路成立（证据）

原厂固件（OpenWrt 21.02.1 / AXON middleware）里有两条现成机制，被组合起来用：

**a) 配置恢复 = 任意 root 文件写**
`/sbin/sysupgrade -r <file>` 的实现原文：

```sh
tar -C / -x${TAR_V}zf "$CONF_RESTORE"
```

AXON 的 `LuiCgiSetConfigRestoreRequestHandler` 处理
`POST /cgi/cgi_set?...FileType=VENDOR_CFG` 的 multipart 上传，然后走这条恢复。
→ 压缩包里的 `etc/...`、`opt/...` 会被原样落到 `/` 下。

**b) 引导自更新 = 原厂自己擦写 mtd0**
`/etc/init.d/bootloader`（START=96）：

```sh
new_version="1.7"
...
version=$(fw_printenv -n version ...)
if [ ${new_version_major} -gt ${version_major} ]; then perform_update; fi

perform_update() {
	flash_erase -q /dev/mtd0 0 0
	nandwrite -q /dev/mtd0 /opt/econet/tcboot.bin
	fw_setenv version ${new_version}
}
```

→ 只要 `/opt/econet/tcboot.bin` 是**你的** U-Boot，且 env `version` 比 1.7 旧，
下一次启动由原厂脚本完成 `mtd0` 写入。**我们不直接写 flash。**

所以本工具做的事只有：投递一个文件 + 改一个 env，剩下的交给原厂代码。
（原厂分区表：mtd0 `bootloader` 2 MiB @0，mtd1 `uenv` 2 MiB @0x200000，
mtd2 `dsd` 身份 2 MiB @0x400000，mtd3 `tclinux` 64 MiB @0x600000 …）

---

## 2. 三个命令

```bash
cd tmp-xr2010g/xrflash

# 0) 先跑自测（不接设备）
python -m xrflash.test_bootstrap      # 包结构 / stock 客户端 / 备份接收
bash sh_test.sh _t/probe.tar.gz probe # 生成的 payload 在假 mtd 上的行为

# 1) 只读探针：确认通道可用，不碰 flash（强烈建议先做这一步）
python -m xrflash.bootstrap_cli build --plan probe --out probe.tar.gz
python -m xrflash.bootstrap_cli push  --bundle probe.tar.gz --password <标签密码>
#   设备重启后：/etc/xrflash/state/probe.txt 出现 => 通道成立

# 2) 正式：把用户自己的 U-Boot 交给原厂自更新
python -m xrflash.bootstrap_cli build --plan vendor \
    --uboot ./u-boot.bin --backup --pc-ip 192.168.0.2 --out boot.tar.gz
python -m xrflash.bootstrap_cli run --bundle boot.tar.gz --password <标签密码> \
    --backup-dir Backups/$(date +%Y%m%d-%H%M%S)
#   流程：先整片备份到电脑 -> 放 /opt/econet/tcboot.bin -> 设 version=0.1 -> 重启
#   再重启一次：原厂 init 擦写 mtd0 -> 你的 U-Boot 起来

# 3) 之后写固件：用你的 U-Boot 自己的刷机模式 + xrflash 客户端
python -m xrflash.cli --host http://192.168.255.1 flash-fit --file xxx-sysupgrade.itb --yes
```

`push` 会先抓 TLS 证书指纹并固定；`--print-pin` 只打印不登录。

## 3. bundle 里有什么

```
etc/init.d/S99xrflash      # 一次性入口，调用 run.sh 后立即返回
etc/xrflash/run.sh         # 校验哈希 -> 可选备份 -> 放置/写入 -> 设 env -> 重启
etc/xrflash/plan.sh        # 生成好的计划（纯 shell，不依赖 JSON 解析器）
etc/xrflash/manifest.json  # 人看的清单：镜像、目标、哈希
etc/xrflash/img/<files>    # 用户提供的 U-Boot（可选固件）
```

`run.sh` 的硬性规则：

* `state/done` 存在就直接退出（只跑一次）；
* 任何镜像哈希不符 → `state/verify-failed`，**一个字节都不写**；
* 备份失败 → `state/backup-failed`，**不写 flash**；
* 写整分区前，用 `dmesg` 里的坏块记录拦截（`mtd write` 跳坏块会让数据错位）；
* 写完整分区后，按字节读回比对，不一致 → `state/readback-failed` 并且**不重启**；
* `probe` 模式只写 `state/probe.txt`。

## 4. 计划（plan）格式

`--plan` 有三个预设，`--plan custom --plan-file` 可以完全自定义：

| 预设 | 作用 | 会写 flash 吗 |
|---|---|---|
| `probe` | 只写探针文件（+可选整片备份） | 否 |
| `vendor` | 把 U-Boot 放到 `/opt/econet/tcboot.bin`，设 `version=0.1`，交给原厂自更新 | 设备自己写（原厂脚本） |
| `uboot` | 直接用 `mtd write` 写指定分区（进阶，需 `--allow-bootloader` 已内建） | 是 |
| `custom` | 任意"文件/整分区/分区偏移"组合 | 取决于计划 |

自定义示例（`plan.json`）：

```json
{
  "mode": "flash",
  "backup": true,
  "reboot": true,
  "pc_ip": "192.168.0.2",
  "pc_port": 52010,
  "images": [
    {"file": "u-boot.bin", "target": "/opt/econet/tcboot.bin", "mode": "file"},
    {"file": "fw.itb",     "target": "tclinux", "mode": "partition"}
  ],
  "env": [{"key": "bootdelay", "value": "1"}]
}
```

`mode`：`file`（绝对路径）、`partition`（整分区 `mtd write`）、`offset`（分区内
128 KiB 对齐的 `flash_erase` + `nandwrite`）。

## 5. 限制与注意

* **上传体积**：原厂 lighttpd/AXON 对配置文件上传没有文档化上限，但 418 KB 的
  vendor-config 在真机上是被接受的。工具在 bundle > 16 MiB 时给出警告；**固件不要
  塞进这个包**，请走"你的 U-Boot → 刷机模式 → 写 fit 卷"。
* **`version` env 的位置**：`/etc/fw_env.config` 指向 `/dev/mtd1`，工具用的是原厂
  `fw_setenv`，与 `init.d/bootloader` 的读取口径一致。
* **本路径依赖原厂"配置恢复"与"引导自更新"两个功能**，原厂固件若改掉其中任何一个，
  工具会安全失败（探针不出现 / 版本不触发），不会写坏设备。
* **只对自己拥有的设备使用**；这条链路本质是借用原厂的文件投递能力，不要用于批量
  或他人设备。
* 刷机前请保留 `Backups/` 里的整片镜像与 `SHA256.txt`（`backup`/`run --backup-dir`
  会生成），它是唯一的还原凭据。

## 6. 测试覆盖

| 测试 | 覆盖 |
|---|---|
| `test_bootstrap` | 包结构、权限位、哈希、plan 生成、未对齐 offset 拒绝、stock 登录/上传/重启、备份接收 |
| `sh_test.sh probe` | 只写探针，零 flash 写 |
| `sh_test.sh flash` | 哈希通过 → `mtd write` + `fw_setenv` + done |
| `sh_test.sh vendor` | 只放文件 + 设 `version`，**不碰 mtd** |
| `sh_test.sh tampered` | 镜像被改 → 拒绝写、标记 verify-failed |