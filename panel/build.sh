#!/bin/zsh
# 编译 Divoom 律动面板并放到桌面。用法：zsh panel/build.sh
set -e
cd "$(dirname "$0")"
APP="Divoom 律动面板.app"
rm -rf "build/$APP"
mkdir -p "build/$APP/Contents/MacOS" "build/$APP/Contents/Resources"
../.venv/bin/python -I make_icon.py
cp build/AppIcon.icns "build/$APP/Contents/Resources/"
swiftc -O -parse-as-library \
  -sdk /Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk \
  -target arm64-apple-macosx14.0 \
  -o "build/$APP/Contents/MacOS/DivoomPanel" main.swift
cat > "build/$APP/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundleExecutable</key><string>DivoomPanel</string>
  <key>CFBundleIdentifier</key><string>local.divoom.panel</string>
  <key>CFBundleName</key><string>Divoom 律动面板</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSBluetoothAlwaysUsageDescription</key><string>连接 Divoom Timebox Evo 的屏幕，推送律动画面。</string>
  <key>NSAudioCaptureUsageDescription</key><string>抓取系统正在播放的声音，分析鼓点。</string>
</dict></plist>
EOF
codesign --force --sign - "build/$APP"
rm -rf ~/Desktop/"$APP"
cp -R "build/$APP" ~/Desktop/
echo "已放到桌面：~/Desktop/$APP"
