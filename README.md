# Divoom Studio

歌停了，音箱抬眼看你。

在 Mac 上选 **LedFx 律动 → 自动**，让 Timebox Evo 的 256 颗灯珠跟着音乐跳。安静 10 秒，一双蓝眼睛就会冒出来，看看左边，再看看右边。过了一分钟开始犯困，两分钟后干脆把位置让给时钟。再放一首歌，频谱就回来了。

![Divoom Studio 16×16 点阵画面示例](docs/scenes.png)

*时钟上面是橙色的小时，下面是蓝色的分钟。最后三个图标分别表示任务完成、失败和等待确认。*

## 先挑个喜欢的玩法

- **放歌时**，从频谱柱切到火焰、数字雨。支持渐变的效果可以换配色，点星号存起来，下次从菜单栏就能选。勾选「关闭窗口后在菜单栏后台运行」，就能把桌面留给别的窗口。
- **写代码时**，打开「AI 任务提示」，瞄一眼音箱就知道任务还在跑，还是在等你确认。这项功能默认关闭。开启后，面板启动的桥接会读取本项目里的 AI Team 任务状态。独立的 Claude Code 和 Codex 需要[接入本地事件](docs/scenes.md)。
- **想看图案踩拍子**，就在面板里选「节拍图」。自带八款原创 16×16 图案：心跳、光环、星星、音符、闪电、小猫、烟花、隧道。还有两套混搭，每拍换一个图案。换图不用重开面板，在仓库根目录运行 `.venv-ledfx/bin/python -IB tools/beat_gif.py --use cat` 即可，`--list` 列出全部图案。如果正在放节拍图，屏幕当场就换；不然下次选「节拍图」时生效。[看看全部图案](docs/beats.png)
- **想养只桌宠**，就在面板里选大眼睛、小狐狸或橙色方块。它们有自己慢一点的节奏，放在显示器底下刚好。

<details>
<summary>看看 Mac 上的控制面板</summary>

![Divoom Studio 面板中的点阵预览、效果和配色](docs/panel.png)

*这张离屏预览使用模拟画面和状态数据。实际帧率和推屏耗时以连接音箱后的读数为准。*

</details>

## 准备好一台 Mac 和一只 Timebox Evo

当前构建面向 **Apple 芯片 Mac，macOS 14 或更高版本**。音箱用经典蓝牙放歌，屏幕走单独的 BLE 连接。所以能听到歌时，屏幕仍可能在等连接。

原生 SwiftUI 面板负责启动和停止脚本。ScreenCaptureKit 采集 Mac 正在播放的声音，独立运行的 LedFx 在本机生成画面，桥接再将画面压到 16 色，发给音箱。**「暂停」只让屏幕变黑。要结束音频采集，请点「停止」。**

新版目前通过了离线测试，蓝牙长时间重连和实际音画同步还需真机验证。

## 安装、构建与离线检查

以下命令在 macOS「终端」的 zsh 中运行，工作目录为仓库根目录。已有旧版环境可以直接跳到第二步。

<details>
<summary>① 第一次用，准备环境和屏幕地址</summary>

已有配置的机器可以直接跳过这一步。开始前请准备 Xcode Command Line Tools、`uv`、Python 3.12 和 Python 3.14，仓库内的两份依赖清单记录了本机验证过的版本并包含 macOS 专用依赖。

动手前先核对 SDK。此项目在 Apple Swift 6.3.3 和 macOS 26.5 SDK 下进行构建验证，如果本机默认 SDK 与 Swift 不匹配，请先将 `SDKROOT` 指向已安装且兼容的 SDK 目录。

```zsh
swiftc -version
ls -ld /Library/Developer/CommandLineTools/SDKs/MacOSX*.sdk
export SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk
uv venv --python 3.12 .venv-ledfx
uv pip install --python .venv-ledfx/bin/python -r requirements/ledfx-macos-py312.txt
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements/pet-macos-py314.txt
swiftc -O -sdk "$SDKROOT" -target arm64-apple-macosx14.0 -o audiotap/audiotap audiotap/main.swift
mkdir -p ledfx_config
cp -n divoom.example.json divoom.local.json
```

还不知道屏幕地址？打开音箱，在终端运行下面这段命令。它会扫描附近的蓝牙设备 5 秒，只列出名称里带有 Timebox 的设备。macOS 可能会询问是否允许终端使用蓝牙。

```zsh
.venv/bin/python -IB - <<'PY'
import asyncio
from bleak import BleakScanner

for device in asyncio.run(BleakScanner.discover(timeout=5.0)):
    if "timebox" in (device.name or "").lower():
        print(device.name, device.address)
PY
```

找到自己的 `Timebox-Evo-light`，把它旁边的 UUID 填到 `divoom.local.json` 的 `address` 里。这个地址由这台 Mac 的 CoreBluetooth 分配。也可以给启动进程设置环境变量 `DIVOOM_ADDRESS`，它的优先级高于本地文件。请勿把这份本地配置、录音文件、实际运行日志以及 LedFx 用户目录加入版本库。

</details>

<details>
<summary>② 构建面板，放一首歌</summary>

在仓库根目录用 zsh 构建面板，编译完成后直接打开项目内生成的 `.app`。构建产物留在项目内，桌面上的旧版可以照常保留。如果日后移动了项目目录，需要重新构建以更新应用内记录的项目路径。

```zsh
zsh panel/build.sh
open "panel/build/Divoom Studio.app"
```

首次连接前先停止旧面板或其他控制同一设备的脚本，也不要同时启动两个桥接进程。项目放在「文稿」里时，macOS 可能会先询问文件访问权限，面板需要读取这里的配置。启动律动时还需要蓝牙和「录屏与系统录音」权限，后者用于捕获系统播放的声音。

选「LedFx 律动」，点「开始」。等面板显示屏幕已连接，再播放音乐。如果画面有些跟不上，停止后选「低延迟」再启动。这个模式会更早丢掉积压的声音，遇到频繁卡顿可以切回「均衡」。

**点了「开始」，几秒后又停了？** 展开面板底部的「日志」。如果看到 `SCStreamErrorDomain Code=-3801`，请到「系统设置 → 隐私与安全 → 录屏与系统录音」里打开 **Divoom Studio** 的开关，按系统提示退出并重新打开，再点「开始」。旧版「Divoom 律动面板」的授权不会自动转给新版。使用临时签名重新编译后也可能需要重新授权。

</details>

<details>
<summary>③ 手边没有音箱，也能跑的检查</summary>

以下基础检查不连接设备，最后一项会在项目内生成或替换 `preview.png`。

```zsh
.venv-ledfx/bin/python -IB -m unittest discover -s tests
.venv-ledfx/bin/python -IB tools/smoke_offline.py
.venv-ledfx/bin/python -IB bridge_bench.py
zsh panel/build.sh --selftest
.venv/bin/python -IB dance.py --selftest
.venv/bin/python -IB push.py heart --preview
```

`dance.py --selftest` 跑的是合成节拍统计，输出的期望数量仅供比较，不测量 LedFx 的音画延迟。日常请不要默认运行 `bench.py`，它会真实连接设备、调高亮度并推送测试画面。即使使用了 `--no-ble`，单独运行 `ledfx_bridge.py` 仍可能启动本机 LedFx、使用系统音频或修改配置。

</details>

## 素材与许可

小狐狸像素动画来自 HDST 的 [Fox (animated)](https://opengameart.org/content/fox-animated)，授权说明见 [素材原文](assets/fox/readme.txt)。项目原创代码暂未指定许可证，第三方依赖和素材保留各自的许可。
