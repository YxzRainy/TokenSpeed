#!/usr/bin/env bash
# Build an Apple Silicon disk image. No publishing or Developer ID credentials required.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
  echo 'Apple Silicon Mac required for this target.' >&2
  exit 1
fi
for tool in uv uvx npm xcrun iconutil codesign hdiutil; do
  command -v "$tool" >/dev/null || { echo "Missing tool: $tool" >&2; exit 1; }
done

mkdir -p artifacts
work="$(mktemp -d "$PWD/artifacts/mac-build.XXXXXX")"
echo "Build directory: $work"
export UV_PROJECT_ENVIRONMENT="$work/venv"
export MACOSX_DEPLOYMENT_TARGET=13.0
uv sync --locked --no-dev
python="$work/venv/bin/python"
uv pip install --python "$python" pyinstaller==6.22.3
version="$("$python" -c 'from importlib.metadata import version; print(version("tokenspeed"))')"
image="TokenSpeed-$version-macOS-arm64.dmg"

npm --prefix frontend ci
npm --prefix frontend run build
"$python" -m PyInstaller --noconfirm --distpath "$work/dist" --workpath "$work/work" macos/TokenSpeed.spec
xcrun swiftc -parse-as-library -swift-version 5 -O -target arm64-apple-macos13.0 macos/Launcher.swift -o "$work/TokenSpeed"
xcrun swift macos/Icon.swift "$work/TokenSpeed.iconset"
iconutil -c icns "$work/TokenSpeed.iconset" -o "$work/TokenSpeed.icns"
"$python" macos/assemble.py "$work"
app="$work/dist/TokenSpeed.app"
codesign --force --sign - --identifier io.github.yxzrainy.tokenspeed.service "$app/Contents/MacOS/TokenSpeedService"
codesign --force --sign - "$app"
codesign --verify --deep --strict --verbose "$app"
"$python" macos/smoke.py "$app"
xcrun swift macos/Background.swift "$work"
uvx --from dmgbuild==1.6.7 dmgbuild -s macos/dmg.py -D "work=$work" TokenSpeed "$work/$image"
hdiutil verify "$work/$image"
(cd "$work" && shasum -a 256 "$image" > "$image.sha256")
echo "Ad-hoc signed, not notarized: $work/$image"
