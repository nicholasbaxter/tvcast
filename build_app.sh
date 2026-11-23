#!/bin/bash
# Builds tvcast.app next to this script. Run it again after editing tvcast.py,
# because the app carries its own copy.
set -euo pipefail
cd "$(dirname "$0")"
APP="tvcast.app"
VERSION="$(cat VERSION)"
MIN_MACOS="11.0"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "Building $APP ..."
rm -rf "$APP"
osacompile -s -o "$APP" app/launcher.applescript          # -s: stays open in the Dock
cp tvcast.py "$APP/Contents/Resources/tvcast.py"

if [ ! -f app/tvcast.icns ]; then
  echo "  drawing icon ..."
  python3 app/make_icon.py "$TMP/icon.png"
  mkdir "$TMP/tvcast.iconset"
  for s in 16 32 128 256 512; do
    sips -z $s $s "$TMP/icon.png" --out "$TMP/tvcast.iconset/icon_${s}x${s}.png" >/dev/null
    sips -z $((s * 2)) $((s * 2)) "$TMP/icon.png" --out "$TMP/tvcast.iconset/icon_${s}x${s}@2x.png" >/dev/null
  done
  iconutil -c icns "$TMP/tvcast.iconset" -o app/tvcast.icns
fi
PL="$APP/Contents/Info.plist"
# osacompile's stub ships its own icon: droplet.icns/applet.icns plus an asset catalog
# (Assets.car, named by CFBundleIconName) that macOS 11+ prefers over any .icns. Drop
# all of it and point the bundle at ours.
rm -f "$APP/Contents/Resources/"{applet,droplet}.icns "$APP/Contents/Resources/Assets.car"
cp app/tvcast.icns "$APP/Contents/Resources/tvcast.icns"
plutil -replace CFBundleIconFile -string "tvcast" "$PL"
plutil -remove CFBundleIconName "$PL" 2>/dev/null || true
plutil -replace CFBundleIdentifier -string "local.tvcast" "$PL"
plutil -replace CFBundleName -string "tvcast" "$PL"
plutil -replace CFBundleDisplayName -string "tvcast" "$PL"
plutil -replace CFBundleShortVersionString -string "$VERSION" "$PL"
plutil -replace CFBundleVersion -string "$VERSION" "$PL"
plutil -replace LSMinimumSystemVersion -string "$MIN_MACOS" "$PL"
plutil -remove LSMinimumSystemVersionByArchitecture "$PL" 2>/dev/null || true
plutil -replace NSLocalNetworkUsageDescription -string \
  "tvcast finds your TV on your home network and sends videos to it." "$PL"
# Accept videos and folders dropped on the icon / "Open With".
plutil -replace CFBundleDocumentTypes -json '[
  {"CFBundleTypeName":"Video","CFBundleTypeRole":"Viewer","LSHandlerRank":"Alternate",
   "LSItemContentTypes":["public.movie","public.mpeg-4","com.apple.quicktime-movie","public.avi",
     "public.mpeg-2-transport-stream","org.webmproject.webm","org.matroska.mkv","public.folder"]},
  {"CFBundleTypeName":"Video file","CFBundleTypeRole":"Viewer","LSHandlerRank":"Alternate",
   "CFBundleTypeExtensions":["mkv","webm","ts","m2ts","mts","flv","wmv","asf","3gp","avi","mp4","m4v","mov","mpg","mpeg"]}
]' "$PL"

# osacompile copies the system's applet stub, which is stamped with the build machine's
# macOS version as its minimum, so an app built on a new Mac refuses to start on older
# ones. The stub only calls two Carbon component functions that date back to OS X, so
# lower the stamp.
STUB="$APP/Contents/MacOS/droplet"
SDK="$(otool -l "$STUB" | awk '$1 == "sdk" {print $2; exit}')"
vtool -set-build-version macos "$MIN_MACOS" "${SDK:-$MIN_MACOS}" -replace -output "$STUB.tmp" "$STUB"
mv "$STUB.tmp" "$STUB"     # (vtool warns the signature is now invalid; it is re-signed below)

codesign --force --deep --sign - "$APP" >/dev/null 2>&1    # re-sign after editing the bundle
touch "$APP"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" >/dev/null 2>&1 || true
echo "Done: $(pwd)/$APP"
