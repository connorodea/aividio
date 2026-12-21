#!/usr/bin/env bash
# Build "Aividio.app" and a DMG.
#   macapp/build.sh <version> <server-url> [--unsigned]
# Signs with the first "Developer ID Application" identity in the keychain and notarizes with the notarytool
# keychain profile $VS_NOTARY_PROFILE (default vs-notary). --unsigned skips both, for local testing only.
set -euo pipefail

VERSION="${1:?usage: build.sh <version> <server-url> [--unsigned]}"
SERVER_URL="${2:?usage: build.sh <version> <server-url> [--unsigned]}"
UNSIGNED=0
[[ "${3:-}" == "--unsigned" ]] && UNSIGNED=1
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "version must be X.Y.Z" >&2; exit 2; }
[[ "$SERVER_URL" =~ ^https:// ]] || { echo "server url must be https://" >&2; exit 2; }

HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="${AIVIDIO_MAC_BUILD_DIR:?set AIVIDIO_MAC_BUILD_DIR to a new external build directory}"
[[ ! -e "$OUT" ]] || { echo "build directory exists; preserve it and choose a new directory" >&2; exit 1; }
APP="$OUT/Aividio.app"
DMG="$OUT/Aividio-$VERSION.dmg"
NOTARY_PROFILE="${VS_NOTARY_PROFILE:-vs-notary}"

mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" "$OUT/dmg"

for arch in arm64 x86_64; do
  swiftc -O -swift-version 6 -target "$arch-apple-macos13.0" -o "$OUT/VideoStudio-$arch" \
    "$HERE/Sources/VideoStudio/main.swift" -framework AppKit -framework WebKit
done
lipo -create -output "$APP/Contents/MacOS/VideoStudio" "$OUT/VideoStudio-arm64" "$OUT/VideoStudio-x86_64"

BUILD="$(date -u +%Y%m%d%H%M)"
sed -e "s/__VERSION__/$VERSION/" -e "s/__BUILD__/$BUILD/" -e "s#__SERVER_URL__#$SERVER_URL#" \
  "$HERE/Info.plist" > "$APP/Contents/Info.plist"
plutil -lint "$APP/Contents/Info.plist" >/dev/null

# Icon: a generated 1024px master scaled into an iconset.
ICONSET="$OUT/AppIcon.iconset"
mkdir -p "$ICONSET"
uv run --no-sync python "$HERE/make_icon.py" "$OUT/icon_1024.png"
for size in 16 32 128 256 512; do
  sips -z "$size" "$size" "$OUT/icon_1024.png" --out "$ICONSET/icon_${size}x${size}.png" >/dev/null
  double=$((size * 2))
  sips -z "$double" "$double" "$OUT/icon_1024.png" --out "$ICONSET/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/AppIcon.icns"

IDENTITY=""
if (( ! UNSIGNED )); then
  IDENTITY="$(security find-identity -v -p codesigning | sed -n 's/.*"\(Developer ID Application: [^"]*\)".*/\1/p' | head -1)"
  [[ -n "$IDENTITY" ]] || { echo "no 'Developer ID Application' identity in the keychain (use --unsigned to skip)" >&2; exit 1; }
  codesign --force --options runtime --timestamp --entitlements "$HERE/VideoStudio.entitlements" \
    --sign "$IDENTITY" "$APP"
  codesign --verify --strict --verbose=2 "$APP"
fi

cp -R "$APP" "$OUT/dmg/"
ln -s /Applications "$OUT/dmg/Applications"
hdiutil create -volname "Aividio $VERSION" -srcfolder "$OUT/dmg" -ov -format UDZO "$DMG" >/dev/null

if (( ! UNSIGNED )); then
  codesign --force --timestamp --sign "$IDENTITY" "$DMG"
  xcrun notarytool submit "$DMG" --keychain-profile "$NOTARY_PROFILE" --wait
  xcrun stapler staple "$DMG"
  spctl --assess --type open --context context:primary-signature --verbose "$DMG"
fi
shasum -a 256 "$DMG"
echo "$DMG"
