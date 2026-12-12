# Divoom Studio

在 Apple 芯片 Mac 上使用 Divoom Timebox Evo 的 16×16 像素屏。音箱通过经典蓝牙播放音乐，画面通过单独的 BLE 连接发送。桌面面板管理两套独立的 Python 环境。

- 音乐模式由 ScreenCaptureKit 采集系统输出，桥接进程通过本机 WebSocket 交给 LedFx，再把 DDP 画面压到 16 色后推屏。
- 宠物模式使用本地节拍检测和低帧率动画，可选大眼睛、橙色方块和小狐狸。
- 单张图片可以通过 `push.py` 缩放和预览。

## 首次安装

以下命令适用于 macOS「终端」中的 zsh，工作目录为仓库根目录。已有配置的机器可跳过安装。需要 Xcode Command Line Tools、uv、Python 3.12 和 3.14。两份依赖清单记录本机验证过的版本，包含 macOS 专用依赖。

先检查 SDK。此项目在 Apple Swift 6.3.3 和 macOS 26.5 SDK 下进行构建验证。若本机默认 SDK 与 Swift 不匹配，请将 `SDKROOT` 指向已安装且兼容的 SDK 目录。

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

在本机的 `divoom.local.json` 中填写 `address`。它是 CoreBluetooth 在这台 Mac 上识别屏幕设备所用的 UUID。也可给启动进程设置 `DIVOOM_ADDRESS`，优先于本地文件。不要把此配置、录音、实际运行日志和 LedFx 用户目录加入版本库。

## 本机使用

在「终端」的仓库根目录用 zsh 构建面板。构建产物保留在项目内，桌面旧版可以保留。移动项目后重新构建，以更新应用内的项目路径。

```zsh
zsh panel/build.sh
```

首次连接前请先停止旧面板或其他控制同一设备的脚本。系统会根据发起应用询问蓝牙和「屏幕与系统录音」权限，后者用于捕获系统播放的声音。可在「系统设置 → 隐私与安全性」核对，授权后重新打开应用。使用临时签名重新编译后可能需要重新授权。不要同时启动两个桥接进程。

## 离线检查

在「终端」的仓库根目录用 zsh 运行。以下基础检查不连接设备。最后一项会在项目内生成或替换 `preview.png`。

```zsh
.venv/bin/python -IB dance.py --selftest
.venv/bin/python -IB push.py heart --preview
```

`dance.py --selftest` 是合成节拍统计，输出的期望数量仅供比较。它不测量 LedFx 的音画延迟。`bench.py` 会真实连接设备、调高亮度并推送测试画面。即使使用 `--no-ble`，单独运行 `ledfx_bridge.py` 仍可能启动本机 LedFx、使用系统音频或修改配置。

## 素材与依赖

小狐狸来自 HDST 的 [Fox (animated)](https://opengameart.org/content/fox-animated)，授权说明见 [素材原文](assets/fox/readme.txt)。LedFx 作为独立程序运行，通过本机接口通信。仓库不包含 LedFx 运行环境、二进制文件或用户数据。
