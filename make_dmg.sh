#!/bin/bash
# Builds tvcast.app and packages it as dist/tvcast.dmg (the app plus an Applications
# shortcut to drag it onto). Uses only tools that ship with macOS.
#
# By default the app is ad-hoc signed, so people who download it have to approve it
# once in System Settings. To sign with a Developer ID and notarize it, so it opens
# with no warning, set both of these:
#   SIGN_IDENTITY="Developer ID Application: Your Name (TEAMID)"
#   NOTARY_PROFILE=<profile saved with: xcrun notarytool store-credentials>
set -euo pipefail
cd "$(dirname "$0")"

VERSION="$(cat VERSION)"
APP="tvcast.app"
OUT="dist/tvcast.dmg"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

./build_app.sh

if [ -n "${SIGN_IDENTITY:-}" ]; then
  echo "Signing with $SIGN_IDENTITY ..."
  codesign --force --deep --options runtime --timestamp --sign "$SIGN_IDENTITY" "$APP"
fi
codesign --verify --deep --strict "$APP"

echo "Packaging $OUT ..."
mkdir -p dist
ditto "$APP" "$STAGE/$APP"
ln -s /Applications "$STAGE/Applications"
rm -f "$OUT"
hdiutil create -quiet -volname "tvcast $VERSION" -srcfolder "$STAGE" \
  -fs HFS+ -format UDZO -imagekey zlib-level=9 -ov "$OUT"

if [ -n "${SIGN_IDENTITY:-}" ]; then
  codesign --sign "$SIGN_IDENTITY" --timestamp "$OUT"
  if [ -n "${NOTARY_PROFILE:-}" ]; then
    echo "Notarizing (this usually takes a few minutes) ..."
    xcrun notarytool submit "$OUT" --keychain-profile "$NOTARY_PROFILE" --wait
    xcrun stapler staple "$OUT"
  fi
fi

shasum -a 256 "$OUT" | tee "$OUT.sha256"
echo "Done: $(pwd)/$OUT ($(du -h "$OUT" | cut -f1 | tr -d ' '))"
