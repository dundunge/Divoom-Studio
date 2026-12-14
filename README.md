# Divoom Studio

歌停了，音箱抬眼看你。

Divoom Studio 是一个 Mac 应用，让 Divoom Timebox Evo 的 16×16 像素屏跟着电脑里放的歌跳。放歌时，频谱、火焰、数字雨、踩拍的小图案轮着上。安静 10 秒，一双蓝眼睛冒出来左右张望；过一分钟开始犯困，两分钟后换成时钟。再放一首歌，律动又回来了。

![Divoom Studio 16×16 点阵画面示例](docs/scenes.png)

*时钟上面是橙色的小时，下面是蓝色的分钟。最后三个图标分别表示任务完成、失败和等待确认。*

## 能玩什么

- **听歌律动**：LedFx 的二维效果直接画到音箱上。支持渐变的效果可以换配色，点星号收藏，下次从菜单栏一键切换。
- **自动换场**：选「LedFx 律动 → 自动」，静音时依次换成大眼睛、打瞌睡、时钟，有声音再切回律动。
- **节拍图**：八款原创 16×16 小图案跟着鼓点跳，包括心跳、光环、星星、音符、闪电、小猫、烟花和隧道，还有两套每拍换图的混搭。[看看全部图案](docs/beats.png)
- **桌宠**：大眼睛、小狐狸、橙色方块，各有自己慢悠悠的节奏，放在显示器底下刚好。
- **AI 任务提示**（默认关闭）：写代码时瞄一眼音箱，就知道任务是在跑、等你确认，还是已经完成。用法见[场景说明](docs/scenes.md)。

<details>
<summary>看看控制面板</summary>

![Divoom Studio 面板中的点阵预览、效果和配色](docs/panel.png)

*这张预览使用模拟数据，实际帧率和推屏耗时以连上音箱后的读数为准。*

</details>

## 下载安装

**需要：** Apple 芯片的 Mac（M1 及以后），macOS 14 或更高版本；一台 Divoom Timebox Evo。目前只有 Mac 版，暂不支持 Windows 和 Linux。

1. 到 [Releases](https://github.com/dundunge/Divoom-Studio/releases/latest) 下载 `Divoom-Studio-<版本>-macOS-arm64.dmg`。
2. 打开 DMG，把 **Divoom Studio** 拖进「应用程序」。
3. 这个应用没有经过苹果公证，第一次打开前，请在「终端」里运行一次下面这行命令，解除下载隔离：

   ```zsh
   xattr -dr com.apple.quarantine "/Applications/Divoom Studio.app"
   ```

   不想用终端也可以：先双击打开一次，被拦下后到「系统设置 → 隐私与安全性」，在页面下方点「仍要打开」。如果之后点「开始」没有反应、日志里出现进程被系统终止的提示，再运行一次上面的命令。

安装包里自带 Python、LedFx 和全部依赖，不用另外装任何东西。想核对下载是否完整，可以用 `shasum -a 256` 对照 Release 里的 `.sha256` 文件。

## 第一次连接

1. 打开音箱，用 Mac 的蓝牙连上 `Timebox-Evo-audio` 放歌（和平时用蓝牙音箱一样）。
2. 打开 Divoom Studio，选「LedFx 律动」，点「开始」。
3. 按系统提示允许 **蓝牙** 和 **录屏与系统录音**。前者用来给屏幕推画面，后者用来听 Mac 正在播放的声音，应用不会录屏，也不会保存录音。
4. 第一次启动时，应用会自动在附近查找 `Timebox-Evo-light`，并记下它的地址，之后就不用再找了。面板显示「屏幕已连接」后，放一首歌试试。

音箱用经典蓝牙放歌，屏幕走另一条 BLE 连接，所以能听到歌的时候，屏幕可能还在连接中，等几秒就好。

**「暂停」只让屏幕变黑，「停止」才会结束声音采集。** 画面跟不上节奏时，停止后选「低延迟」再启动。

## 遇到问题

**点了「开始」，几秒后又停了。** 展开面板底部的「日志」。如果看到 `SCStreamErrorDomain Code=-3801`，到「系统设置 → 隐私与安全性 → 录屏与系统录音」打开 **Divoom Studio**，按提示退出并重新打开应用。

**提示没找到音箱。** 确认音箱已开机、在 Mac 附近，并且「系统设置 → 隐私与安全性 → 蓝牙」里允许了 Divoom Studio。同时只能有一个程序控制屏幕，请先关掉手机上的 Divoom App 或其他控制脚本。

**音乐一放屏幕就断开。** 多半是有别的应用（比如某些音乐播放器或会议软件）打开了麦克风。如果 Mac 没有其他麦克风，系统会把音箱当成麦克风，并切到通话模式，屏幕连接随之断开。请到「系统设置 → 隐私与安全性 → 麦克风」关掉不需要的应用，或者给 Mac 接一个别的输入设备，在「声音 → 输入」里设为默认。

**想换节拍图。** 在「终端」里运行：

```zsh
cd ~/Library/Application\ Support/Divoom\ Studio
.venv-ledfx/bin/python -I tools/beat_gif.py --list        # 看全部图案
.venv-ledfx/bin/python -I tools/beat_gif.py --use cat     # 换成小猫
```

正在放节拍图的话，屏幕当场就会换；否则下次选「节拍图」时生效。

## 数据放在哪里，怎么卸载

应用本身在「应用程序」里，运行时的设置、LedFx 配置、日志和设备地址都在 `~/Library/Application Support/Divoom Studio`。

卸载时，把 Divoom Studio 拖进废纸篓，再删掉这个文件夹即可。如果还想撤销权限，到「隐私与安全性」的「蓝牙」和「录屏与系统录音」里移除它。

## 从源码构建

以下命令都在仓库根目录、macOS「终端」的 zsh 中运行。需要 Xcode 命令行工具和 [uv](https://docs.astral.sh/uv/)。

**打一个和 Release 一样的 DMG：**

```zsh
DIVOOM_VERSION=2.0.0 zsh panel/package.sh
```

产物在 `dist/`。脚本会自动下载独立的 Python 3.12，装好依赖，编译面板和 audiotap，签名后跑一遍不连设备的自测，最后生成 DMG。如果本机默认的 macOS SDK 与 Swift 编译器版本不配套（报 `unknown architecture` 或类似错误），先用 `export SDKROOT=…/MacOSX26.5.sdk` 指定一个配套的 SDK。

<details>
<summary>开发时直接用仓库目录运行</summary>

开发模式下，面板直接使用仓库里的两个 Python 环境，数据写在仓库目录（这些文件已在 `.gitignore` 里）。

```zsh
uv venv --python 3.12 .venv-ledfx
uv pip install --python .venv-ledfx/bin/python -r requirements/ledfx-macos-py312.txt
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements/pet-macos-py314.txt
swiftc -O -target arm64-apple-macosx14.0 -o audiotap/audiotap audiotap/main.swift
zsh panel/build.sh
open "panel/build/Divoom Studio.app"
```

设备地址会在第一次从面板启动时自动查找，也可以手动写进 `divoom.local.json` 的 `address`，或者设置环境变量 `DIVOOM_ADDRESS`。请不要把本地配置、录音、运行日志和 `ledfx_config/` 提交到仓库。

</details>

<details>
<summary>不连音箱的检查</summary>

```zsh
.venv-ledfx/bin/python -IB -m unittest discover -s tests
.venv-ledfx/bin/python -IB tools/smoke_offline.py
.venv-ledfx/bin/python -IB bridge_bench.py
zsh panel/build.sh --selftest
.venv/bin/python -IB dance.py --selftest
.venv/bin/python -IB push.py heart --preview
```

`bench.py` 会真实连接设备、调高亮度并推送测试画面，日常不要运行。单独运行 `ledfx_bridge.py` 也会启动本机 LedFx、采集系统声音。

</details>

**发布新版本：** 推一个 `v` 开头的标签，比如 `git tag v2.0.1 && git push origin v2.0.1`。GitHub Actions 会在 Apple 芯片的 Mac 上打包，并把 DMG 发布到 Releases，流程见 [.github/workflows/release.yml](.github/workflows/release.yml)。

## 工作原理

原生 SwiftUI 面板负责启动和停止后台程序。`audiotap` 用 ScreenCaptureKit 采集 Mac 正在播放的声音，交给本机运行的 [LedFx](https://github.com/LedFx/LedFx) 生成画面。桥接程序再把画面压到 16 色，通过 BLE 推给音箱，每帧大约 60 毫秒。桌宠模式不经过 LedFx，由 `dance.py` 自己检测鼓点并作画。

## 素材与许可

小狐狸像素动画来自 HDST 的 [Fox (animated)](https://opengameart.org/content/fox-animated)，授权说明见[素材原文](assets/fox/readme.txt)。项目原创代码暂未指定许可证，第三方依赖和素材保留各自的许可，安装包中自带的 Python 和各依赖库同样适用各自的许可。
