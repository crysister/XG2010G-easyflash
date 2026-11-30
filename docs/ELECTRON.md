# XG2010G 刷机工具箱 · 单文件 Electron 客户端

**一个文件**：`XG2010G_Toolkit.js`（约 72 KB）。没有 npm 依赖，所有逻辑都在里面：
协议客户端、原厂页面客户端、免拆引导建包（自己实现的 tar.gz）、PC 端备份接收、内联的界面。

Electron 只是运行时（和浏览器一样），不参与业务逻辑。

**设备型号：XG2010G（Gemtek XG2010G）**。固件标识 `XG2010G_fw_*`，引导在 `/api/device` 里上报
`model = "Gemtek XG2010G"`。工具对型号做的是**包含匹配**（`xg2010g` / `gemtek`），
不是死字符串，接错设备时界面会给出 `⚠ 型号不是 XG2010G` 的提示而不是静默继续。

## 直接运行

本目录已经装好 Electron：

```bat
node_modules\electron\dist\electron.exe XG2010G_Toolkit.js
```

或（任何有 Electron 的环境）：

```bat
npx electron .
```

## 自检（不需要硬件）

```bat
node XG2010G_Toolkit.js --selftest     :: 起一个内置假设备，跑 probe/写入/备份/建包
electron XG2010G_Toolkit.js --check    :: 只启动界面，检查脚本是否跑通后退出
```

自检输出最后一行是 `自检通过（0 失败）` 即正常。

## 真机流程

1. 网线插设备 **LAN4**，电脑网口设 **192.168.255.2/24**（或在「设备」页用网卡助手）。
2. 「连接并探测」→ 看到型号 / `U-Boot 2026.07-wiro-*` / 512 MiB。
3. 「备份」页：
   - **整片备份 spi-nand0**（约 512 MiB，选一个目录）；
   - 完成后顶部「备份门禁」变绿，**「刷写」页的引导链 / 裸写 / 整片恢复才会解锁**。
4. 「刷写」页按顺序：BL2 → U-Boot FIP → 身份 factory → 系统固件。
   每一步都要求设备回执；出现 `Skipping bad block` 立即中止，且不会自动重试。
5. 「免拆引导」页用于**仍在跑原厂系统**的机器：生成 vendor-config 包（可离线）→
   填 Admin Password → 上传并重启（勾选先备份时会同时开 TCP 52010 收整片备份）。

## 界面上的硬规则

| 规则 | 位置 |
|---|---|
| 没做整片备份，BL2/FIP/裸写/整片恢复按钮禁用 | 备份页门禁 |
| 上传原厂包前必须确认“这是你自己的设备” | 免拆引导页确认框 |
| 写入必须匹配设备回执字符串 | 客户端 `flashFile()` |
| 裸写必须 128 KiB 对齐，坏块即中止 | 客户端 `writeRaw()` |
| 整片恢复：1 MiB 数据窗口逐窗双哈希，2 MiB 引导窗口最后写 | 客户端 `restoreV2()` |

## 打成单文件 EXE（可选）

```bat
npm i -D electron-builder
npx electron-builder --win portable
```

`dist\*.exe` 就是单文件可执行程序（约 80–100 MB，内含 Electron）。不打包也能直接用上面的命令运行。

## 已知环境坑

- 如果环境里设置了 `ELECTRON_RUN_AS_NODE=1`，Electron 会当 Node 跑，界面起不来。
  程序会直接提示这一点；清除该变量即可。
- 没有 GPU/合成器的远程会话里，`--shot` 截图可能拿到 0×0，但界面本身正常。

## 文件

| 文件 | 说明 |
|---|---|
| `XG2010G_Toolkit.js` | 单文件客户端（本目录唯一需要的业务文件） |
| `layouts/xg2010g-stock.json` | 原厂 7 分区布局（整片拼装用） |
| `XG2010G_Toolkit.pyw` | 同功能的 Python/Tk 单文件版（备用） |
| `_t/gui-xg2010g.png` | 界面截图 |


## 单文件 EXE（已构建）

| 项 | 值 |
|---|---|
| 文件 | `XG2010G_Toolkit.exe` |
| 大小 | 70.6 MB（内含 Electron 33 + 应用） |
| SHA-256 | `ceef74c53d6115722c845a05cc4e15ed16f1ff7ddb5a423de61267327cf368d8` |
| 运行 | 双击即可；首次启动会解压到 `%TEMP%`，之后启动更快 |

已实际验证：双击后窗口标题为 **XG2010G 刷机工具箱**；打包进 `app.asar` 的内容为
`XG2010G_Toolkit.js` + `layouts/xg2010g-stock.json` + `package.json`。

**注意**：未做代码签名，Windows SmartScreen 会提示"未知发布者"（点"更多信息 → 仍要运行"）；
部分杀软对 NSIS 自解压壳有误报，可加白名单。要正式分发建议买代码签名证书后重打：
`set CSC_LINK=证书.pfx & set CSC_KEY_PASSWORD=密码 & npx electron-builder --win portable`。

重新打包（改了 JS 之后）：

``bat
npx electron-builder --win portable --x64
``
