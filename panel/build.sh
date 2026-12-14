#!/bin/zsh
# 编译 Divoom Studio（新版原生面板）到 panel/build/Divoom Studio.app。
#   zsh panel/build.sh                    # 编译（ad-hoc 签名）
#   zsh panel/build.sh --selftest         # 编译后跑无界面自测（假桥接，不碰蓝牙 / LedFx / 音频）
#   DIVOOM_SIGN_IDENTITY="证书名" zsh panel/build.sh   # 或 --sign "证书名"：用自选代码签名身份，重编译后录屏权限不失效
#   SDKROOT=/path/MacOSX26.5.sdk zsh panel/build.sh    # 指定 SDK；不指定就自动找与当前 swiftc 匹配的 MacOSX SDK
#   zsh panel/build.sh --release          # 发布版骨架到 dist/（不记项目路径，连 audiotap 一起编），由 panel/package.sh 调用
# 不复制到桌面；正在运行时拒绝覆盖。
set -euo pipefail
PANEL=${0:A:h}
ROOT=${PANEL:h}
APP_NAME="Divoom Studio"
EXE="DivoomStudio"
BUNDLE_ID="local.divoom.studio"
TARGET="arm64-apple-macosx14.0"
OUT="$PANEL/build/$APP_NAME.app"
IDENTITY=${DIVOOM_SIGN_IDENTITY:-}
SELFTEST=0
RELEASE=0
VERSION=${DIVOOM_VERSION:-2.0}
ICON_PY=${DIVOOM_PY:-$ROOT/.venv/bin/python}   # 现做图标用的 Python（要有 Pillow）

while (( $# )); do
  case $1 in
    --selftest) SELFTEST=1 ;;
    --sign) shift; IDENTITY=${1:-} ;;
    --release) RELEASE=1 ;;
    *) print -u2 "不认识的参数：$1"; exit 2 ;;
  esac
  shift
done

die() { print -u2 "✕ $*"; exit 1; }

if (( RELEASE )); then
  OUT="$ROOT/dist/$APP_NAME.app"
fi

# 正在运行的新面板不能被覆盖（按可执行文件查，不管是怎么启动的）
if [[ -e "$OUT/Contents/MacOS/$EXE" ]] && [[ -n $(lsof -t -- "$OUT/Contents/MacOS/$EXE" 2>/dev/null) ]]; then
  die "$APP_NAME 正在运行，先退出它再编译（避免改写正在运行的程序）"
fi

mkdir -p "$PANEL/build" "${OUT:h}"
STAGE=$(mktemp -d "${OUT:h}/.staging.XXXXXX")
trap 'rm -rf "$STAGE"' EXIT

# ---- 选 SDK：SDKROOT 优先，否则在本机 MacOSX*.sdk 里找第一个能被当前 swiftc 编过的 ----
print -r -- 'import SwiftUI' > "$STAGE/probe.swift"
probe() { swiftc -typecheck -sdk "$1" -target "$TARGET" "$STAGE/probe.swift" >/dev/null 2>&1 }
SDK=""
if [[ -n ${SDKROOT:-} ]]; then
  probe "$SDKROOT" || die "SDKROOT 指定的 SDK 与当前 swiftc 不匹配：${SDKROOT:t}"
  SDK=$SDKROOT
else
  typeset -aU cands
  default_sdk=$(xcrun --sdk macosx --show-sdk-path 2>/dev/null || true)
  [[ -n $default_sdk ]] && cands+=(${default_sdk:A})
  for d in /Library/Developer/CommandLineTools/SDKs /Applications/Xcode*.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs(N); do
    [[ -d $d ]] || continue
    for s in $(ls -d "$d"/MacOSX*.sdk 2>/dev/null | sed 's/.*MacOSX\([0-9.]*\)\.sdk$/\1 &/' | sort -rV | cut -d' ' -f2-); do
      cands+=(${s:A})
    done
  done
  for s in $cands; do
    if probe "$s"; then SDK=$s; break; fi
  done
  [[ -n $SDK ]] || die "本机没有与当前 swiftc 匹配的 MacOSX SDK；可用 SDKROOT=… 指定"
fi
print "SDK：${SDK:t}"

# ---- 编译到临时目录 ----
APP="$STAGE/$APP_NAME.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
swiftc -O -parse-as-library -swift-version 5 \
  -sdk "$SDK" -target "$TARGET" \
  -o "$APP/Contents/MacOS/$EXE" "$PANEL"/studio/*.swift
if (( RELEASE )); then
  mkdir -p "$APP/Contents/Resources/app/audiotap"
  swiftc -O -sdk "$SDK" -target "$TARGET" -o "$APP/Contents/Resources/app/audiotap/audiotap" "$ROOT/audiotap/main.swift"
fi

# 图标：沿用已生成的 AppIcon.icns，没有才现做
if [[ ! -f "$PANEL/build/AppIcon.icns" ]]; then
  "$ICON_PY" -I "$PANEL/make_icon.py"
fi
cp "$PANEL/build/AppIcon.icns" "$APP/Contents/Resources/"

cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundleExecutable</key><string>$EXE</string>
  <key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
  <key>CFBundleName</key><string>$APP_NAME</string>
  <key>CFBundleDisplayName</key><string>$APP_NAME</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$VERSION</string>
  <key>CFBundleVersion</key><string>$(date +%Y%m%d%H%M)</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSBluetoothAlwaysUsageDescription</key><string>连接 Divoom Timebox Evo 的屏幕，推送律动画面。</string>
  <key>NSAudioCaptureUsageDescription</key><string>抓取系统正在播放的声音，分析鼓点。</string>
</dict></plist>
EOF
# 项目目录用 plutil 写入，路径里的特殊字符不会弄坏 plist
if (( RELEASE )); then
  plutil -insert DivoomBundled -bool true "$APP/Contents/Info.plist"   # 发布版：数据放 Application Support
else
  plutil -insert DivoomProjectDir -string "$ROOT" "$APP/Contents/Info.plist"
fi
plutil -lint -s "$APP/Contents/Info.plist"

if [[ -n $IDENTITY ]]; then
  codesign --force --timestamp=none --sign "$IDENTITY" "$APP" || die "用自选签名身份签名失败（检查钥匙串里的代码签名证书名）"
  print "签名：自选身份"
else
  codesign --force --sign - "$APP"
  print "签名：ad-hoc（每次重编译后录屏权限要重新勾；想免重勾请用 --sign）"
fi
codesign --verify --strict "$APP"

# ---- 原子换上：旧版本先挪开再放新的，不在原地改写 ----
if [[ -e $OUT ]]; then
  mv "$OUT" "$STAGE/previous.app"
fi
mv "$APP" "$OUT"
print "已编译：${OUT#$ROOT/}"

if (( SELFTEST )); then
  "$OUT/Contents/MacOS/$EXE" --selftest
fi
