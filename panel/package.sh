#!/bin/zsh
# 打发布版 DMG：dist/Divoom-Studio-<版本>-macOS-arm64.dmg
#   zsh panel/package.sh                  # 版本取 DIVOOM_VERSION，默认 0.0.0-dev
#   DIVOOM_VERSION=2.0.0 zsh panel/package.sh
# 需要：Xcode 命令行工具（swiftc / codesign / hdiutil）、uv、git。有几个依赖要现编（如 pyflac），
# 本机默认 SDK 与编译器不配套时先 export SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk。
# .app 自带一份独立 CPython 3.12 和全部依赖（LedFx、bleak、Pillow…），装好即用；
# 运行时数据在 ~/Library/Application Support/Divoom Studio（见 panel/studio/Store.swift 的 BundledRuntime）。
# 只用 ad-hoc 签名，没有公证：首次打开要在「隐私与安全性」里放行，README 里有说明。
set -euo pipefail
PANEL=${0:A:h}
ROOT=${PANEL:h}
VERSION=${DIVOOM_VERSION:-0.0.0-dev}
PYVER=3.12
APP_NAME="Divoom Studio"
DIST="$ROOT/dist"
APP="$DIST/$APP_NAME.app"
DMG="$DIST/Divoom-Studio-$VERSION-macOS-arm64.dmg"

die() { print -u2 "✕ $*"; exit 1; }
step() { print "\n== $* =="; }

[[ $(uname -m) == arm64 ]] || die "只支持在 Apple 芯片 Mac 上打包"
for t in swiftc codesign hdiutil git uv; do
  command -v $t >/dev/null || die "缺少 $t"
done
cd "$ROOT"

mkdir -p "$DIST"
WORK=$(mktemp -d "$DIST/.work.XXXXXX")
trap 'rm -rf "$WORK"' EXIT
rm -rf "$APP" "$DMG" "$DMG.sha256"

# ---- 1. 独立 CPython（uv 管理的 python-build-standalone，可整体搬家）----
step "准备 Python $PYVER"
uv python install --quiet $PYVER
SRC=$(uv python find --managed-python $PYVER)
PREFIX=${SRC:A:h:h}
[[ -x $PREFIX/bin/python$PYVER ]] || die "没找到 uv 管理的 Python：$PREFIX"
cp -R "$PREFIX" "$WORK/python"
PY="$WORK/python/bin/python3"
rm -f "$WORK/python/lib/python$PYVER/EXTERNALLY-MANAGED"

step "安装依赖"
uv pip install --quiet --python "$PY" --break-system-packages \
  -r "$ROOT/requirements/ledfx-macos-py312.txt"
"$PY" -I -c "import ledfx, bleak, divoom_protocol, numpy, PIL, objc, CoreBluetooth; print('依赖可导入')"

step "精简 Python"
L="$WORK/python/lib/python$PYVER"
rm -rf "$L/test" "$L/idlelib" "$L/turtledemo" "$WORK/python/include" "$WORK/python/share"
# bin 里只留解释器本身：其余脚本的 #! 指向打包机上的路径，搬家后用不了
for f in "$WORK/python/bin"/*(N); do
  case ${f:t} in python3|python$PYVER) ;; *) rm -f "$f" ;; esac
done
find "$WORK/python" -name __pycache__ -type d -prune -exec rm -rf {} +
# 指向包外的绝对软链会让签名失败，也说明没打包干净
bad=$(find "$WORK/python" -type l -exec sh -c 'case $(readlink "$1") in /*) echo "$1";; esac' _ {} \;)
[[ -z $bad ]] || die "Python 目录里有绝对路径软链：$bad"

# ---- 2. 面板 + audiotap ----
step "编译面板和 audiotap"
DIVOOM_VERSION=$VERSION DIVOOM_PY="$PY" zsh "$PANEL/build.sh" --release
RES="$APP/Contents/Resources"
mv "$WORK/python" "$RES/python"
PY="$RES/python/bin/python3"

# ---- 3. 代码：只拿 Git 里跟踪的运行文件（不带测试、面板源码和本机私有配置）----
step "复制脚本和素材"
git -C "$ROOT" ls-files -z -- '*.py' 'assets/' ':!:tests/' ':!:panel/' \
  | tar --null -T - -cf - | tar -xf - -C "$RES/app"
for f in ledfx_bridge.py dance.py push.py tools/beat_gif.py assets/fox/readme.txt; do
  [[ -f "$RES/app/$f" ]] || die "包里缺少 $f"
done

# 预编译字节码，unchecked-hash：运行时不再往 .app 里写 __pycache__（写了会破坏签名）
"$PY" -I -m compileall -q -j 0 --invalidation-mode unchecked-hash "$RES/python/lib" >/dev/null \
  || print "（有少数文件没法预编译，不影响运行）"

# ---- 4. 签名：里面每个 Mach-O 先单独 ad-hoc 签，再签整个 .app ----
step "签名"
typeset -a machos
while IFS= read -r -d '' f; do
  [[ $(file -b "$f") == Mach-O* ]] && machos+=("$f")
done < <(find "$RES" -type f \( -name '*.so' -o -name '*.dylib' -o -perm -u+x \) -print0)
print "Mach-O 文件 ${#machos} 个"
for ((i = 1; i <= ${#machos}; i += 200)); do
  codesign --force --sign - --timestamp=none "${(@)machos[i,i+199]}" >/dev/null 2>&1 \
    || codesign --force --sign - --timestamp=none "${(@)machos[i,i+199]}"
done
codesign --force --sign - --timestamp=none "$APP"
codesign --verify --deep --strict "$APP"

# ---- 5. 自测：按发布版的方式铺运行目录，跑一遍不连设备的检查 ----
step "自测"
RT="$WORK/runtime"
"$APP/Contents/MacOS/DivoomStudio" --prepare-runtime "$RT"
"$APP/Contents/MacOS/DivoomStudio" --prepare-runtime "$RT"      # 第二次：已有软链要能原样留下
RPY="$RT/.venv-ledfx/bin/python"
"$RPY" -I -c "import sys; assert sys.prefix.startswith('$RES/python'), sys.prefix; print('Python 前缀正确')"
"$RT/.venv-ledfx/bin/ledfx" --version
( cd "$RT" && "$RT/.venv/bin/python" -I -u dance.py --selftest | tail -n 2 )
( cd "$RT" && "$RPY" -I push.py heart --preview >/dev/null && [[ -s preview.png ]] && print "预览图已生成" )
( cd "$RT" && "$RPY" -I tools/beat_gif.py --list >/dev/null && print "节拍图工具可用" )
[[ -z $(find "$APP" -name __pycache__ -newer "$APP/Contents/Info.plist" -path '*Resources/app*') ]] \
  || die "运行时往 .app 里写了 __pycache__"
DIVOOM_PROJECT_DIR="$RT" "$APP/Contents/MacOS/DivoomStudio" --selftest | tail -n 1
codesign --verify --deep --strict "$APP"                          # 跑完自测签名仍然完好

# ---- 6. DMG ----
step "生成 DMG"
STAGE="$WORK/dmg"
mkdir -p "$STAGE"
ditto "$APP" "$STAGE/$APP_NAME.app"
ln -s /Applications "$STAGE/Applications"
hdiutil create -quiet -volname "$APP_NAME $VERSION" -srcfolder "$STAGE" -fs HFS+ -format UDZO -ov "$DMG"
( cd "$DIST" && shasum -a 256 "${DMG:t}" > "${DMG:t}.sha256" )
print "\n已生成：${DMG#$ROOT/}（$(du -h "$DMG" | cut -f1)）"
cat "$DMG.sha256"
