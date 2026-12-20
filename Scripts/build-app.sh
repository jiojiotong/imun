#!/bin/bash
# Builds imun with SwiftPM and wraps the product into a .app bundle.
# Usage: Scripts/build-app.sh [debug|release]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT"

if [ $# -gt 1 ]; then
  echo "usage: $(basename "$0") [debug|release]" >&2; exit 2
fi
CONF="${1:-debug}"
case "$CONF" in
  debug|release) ;;
  *) echo "usage: $(basename "$0") [debug|release]" >&2; exit 2 ;;
esac
source "$ROOT/Scripts/app-identity.sh"
case "$APP_NAME" in
  ''|*/*|*\\*|.*) echo "ERROR: APP_NAME '$APP_NAME' is not a plain app name" >&2; exit 1 ;;
esac
# The SwiftPM executable product keeps its historical name
# (Package.swift: .executable(name: "Coda")); the bundle and
# the executable inside it carry the app name. Building
# Building the app-named product (imun) named a product
# that does not exist, so this script -- and CI/release
# with it -- failed.
SWIFT_PRODUCT="$(grep -v '^[[:space:]]*//' "$ROOT/Package.swift" | sed -n 's/.*\.executable(name: "\([^"]*\)".*/\1/p' | head -n1)"
[ -n "$SWIFT_PRODUCT" ] || { echo "ERROR: no executable product in Package.swift" >&2; exit 1; }
BUNDLE_ID="${CODA_BUILD_BUNDLE_ID:-$BUNDLE_ID}"
# Version resolution: environment > version.env > defaults.
ENV_MARKETING_VERSION="${MARKETING_VERSION:-}"
ENV_BUILD_NUMBER="${BUILD_NUMBER:-}"
MARKETING_VERSION="0.1.3"
BUILD_NUMBER="1"
[ -f "$ROOT/version.env" ] && source "$ROOT/version.env"
[ -n "$ENV_MARKETING_VERSION" ] && MARKETING_VERSION="$ENV_MARKETING_VERSION"
[ -n "$ENV_BUILD_NUMBER" ] && BUILD_NUMBER="$ENV_BUILD_NUMBER"
# version.env is sourced AFTER the identity checks above and
# could overwrite APP_NAME/BUNDLE_ID/REPO/DEVELOPER_NAME (an
# APP_NAME of ../../x moved the bundle outside .build/app).
# Re-validate every identity field it may have touched, and
# reject control characters xml_escape cannot represent.
case "$APP_NAME" in
  ''|*/*|*\\*|.*) echo "ERROR: APP_NAME '$APP_NAME' is not a plain app name" >&2; exit 1 ;;
esac
for value in "$APP_NAME" "$BUNDLE_ID" "$REPO" "$DEVELOPER_NAME"; do
  if printf '%s' "$value" | LC_ALL=C grep -q '[[:cntrl:]]'; then
    echo "ERROR: identity value contains control characters" >&2; exit 1
  fi
done
if ! printf '%s' "$BUNDLE_ID" | grep -Eq '^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$'; then
  echo "ERROR: BUNDLE_ID '$BUNDLE_ID' is not a bundle identifier" >&2; exit 1
fi
if ! printf '%s' "$REPO" | grep -Eq '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'; then
  echo "ERROR: REPO '$REPO' is not owner/name" >&2; exit 1
fi

# Dotted-numeric shape, not just the character set: "1..2",
# "." and "1." passed the old check and landed in the plist.
if ! printf '%s' "$MARKETING_VERSION" | grep -Eq '^[0-9]+(\.[0-9]+)*$'; then
  echo "ERROR: MARKETING_VERSION '$MARKETING_VERSION' is not a dotted version" >&2; exit 1
fi
case "$BUILD_NUMBER" in
  *[!0-9]*|'') echo "ERROR: BUILD_NUMBER '$BUILD_NUMBER' is not a number" >&2; exit 1 ;;
esac
# Values interpolated into Info.plist below are XML-escaped:
# an app name/version carrying & or < used to corrupt the plist.
xml_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
APP_NAME_XML="$(xml_escape "$APP_NAME")"
BUNDLE_ID_XML="$(xml_escape "$BUNDLE_ID")"
REPO_XML="$(xml_escape "$REPO")"
DEVELOPER_NAME_XML="$(xml_escape "$DEVELOPER_NAME")"
SPARKLE_FEED_URL="https://github.com/$REPO/releases/latest/download/appcast.xml"
SPARKLE_PUBLIC_ED_KEY="$(printf '%s' "${CODA_SPARKLE_PUBLIC_ED_KEY:-}" | tr -d '[:space:]')"
# An Ed25519 public key is 32 bytes: 44 base64 chars with one
# pad. A truncated/pasted-wrong key shipped in the plist and
# Sparkle refused every update signature at runtime instead.
if [ -n "$SPARKLE_PUBLIC_ED_KEY" ] && ! printf '%s' "$SPARKLE_PUBLIC_ED_KEY" | grep -Eq '^[A-Za-z0-9+/]{43}=$'; then
  echo "ERROR: CODA_SPARKLE_PUBLIC_ED_KEY is not a 32-byte base64 Ed25519 key" >&2; exit 1
fi
# These two ride into the plist below too; REPO_XML escaping
# only covered the separate repository key, so an & in the
# repo path corrupted the feed URL entry.
SPARKLE_FEED_URL_XML="$(xml_escape "$SPARKLE_FEED_URL")"
SPARKLE_PUBLIC_ED_KEY_XML="$(xml_escape "$SPARKLE_PUBLIC_ED_KEY")"

BUILD_DIR="$ROOT/.build/app"
APP_BUNDLE="$BUILD_DIR/$APP_NAME.app"

# ARCHES="arm64 x86_64" builds a universal binary (CI release); default is
# the host architecture for fast dev loops. Each architecture is built on its
# own and the slices are joined with lipo.

# Extra SwiftPM flags from the environment, e.g. on a Command-Line-Tools-only
# macOS 27 machine: SWIFT_BUILD_FLAGS="--build-system native" together with
# SDKROOT=…/MacOSX26.5.sdk (the Swift Build backend wants a `metal` compiler
# CLT does not ship, and the 27 SDK's SwiftUI macros need a plugin it lacks).
EXTRA_FLAGS=()
# Word-splitting is intended; glob expansion is not: a flag
# like --define=* expanded to filenames in the repo root.
set -f
for flag in ${SWIFT_BUILD_FLAGS:-}; do
  EXTRA_FLAGS+=("$flag")
done
set +f

# Record the real SDK version in the linked binary. Left to itself, SwiftPM
# passes the deployment target as both the minimum *and* the SDK version on
# the linker's `-platform_version` flag, so the app reads as one built with
# the macOS 15 SDK — and the system then gives it the legacy window
# appearance on macOS 26/27 (no current-generation chrome) even though it was
# built on a machine running the new SDK.
SDK_VERSION="$(xcrun --show-sdk-version 2>/dev/null || true)"
if [ -n "$SDK_VERSION" ]; then
  EXTRA_FLAGS+=(-Xlinker -platform_version -Xlinker macos -Xlinker 15.0 -Xlinker "$SDK_VERSION")
fi

# ${arr[@]+...} keeps macOS's bash 3.2 happy under set -u with empty arrays
build_slice() { # [triple] — prints nothing; sets SLICE_BIN_PATH
  local triple_flags=()
  [ -n "${1:-}" ] && triple_flags=(--triple "$1")
  swift build -c "$CONF" ${EXTRA_FLAGS[@]+"${EXTRA_FLAGS[@]}"} \
    ${triple_flags[@]+"${triple_flags[@]}"} --product "$SWIFT_PRODUCT"
  SLICE_BIN_PATH="$(swift build -c "$CONF" ${EXTRA_FLAGS[@]+"${EXTRA_FLAGS[@]}"} \
    ${triple_flags[@]+"${triple_flags[@]}"} --show-bin-path)"
}

SLICE_BINARIES=()
if [ -n "${ARCHES:-}" ]; then
  set -f # ARCHES='*' must not glob-expand to repo filenames
  for arch in $ARCHES; do
    case "$arch" in
      arm64|x86_64) ;;
      *) echo "ERROR: ARCHES entry '$arch' is not arm64/x86_64" >&2; exit 1 ;;
    esac
    case " ${SEEN_ARCHES:-} " in
      *" $arch "*) echo "ERROR: ARCHES lists $arch twice (lipo refuses duplicate slices)" >&2; exit 1 ;;
    esac
    SEEN_ARCHES="${SEEN_ARCHES:-} $arch"
    build_slice "$arch-apple-macosx"
    SLICE_BINARIES+=("$SLICE_BIN_PATH/$SWIFT_PRODUCT")
    # Resources below use the first slice's tree;
    # every slice carries the same resources.
    BIN_PATH="${BIN_PATH:-$SLICE_BIN_PATH}"
  done
  set +f
else
  build_slice ""
  BIN_PATH="$SLICE_BIN_PATH"
  SLICE_BINARIES+=("$BIN_PATH/$SWIFT_PRODUCT")
fi

rm -rf "$BUILD_DIR"
mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"

if [ "${#SLICE_BINARIES[@]}" -gt 1 ]; then
  lipo -create "${SLICE_BINARIES[@]}" -output "$APP_BUNDLE/Contents/MacOS/$APP_NAME"
else
  cp "${SLICE_BINARIES[0]}" "$APP_BUNDLE/Contents/MacOS/$APP_NAME"
fi
chmod +x "$APP_BUNDLE/Contents/MacOS/$APP_NAME"

# Embed Sparkle.framework (SwiftPM binary artifact) into Contents/Frameworks.
SPARKLE_FW="$(find "$ROOT/.build/artifacts" -type d -name 'Sparkle.framework' -path '*macos*' 2>/dev/null | head -n1)"
if [ -z "$SPARKLE_FW" ]; then
  echo "ERROR: Sparkle.framework not found under .build/artifacts" >&2
  exit 1
fi
mkdir -p "$APP_BUNDLE/Contents/Frameworks"
cp -a "$SPARKLE_FW" "$APP_BUNDLE/Contents/Frameworks/"

# Localization tables → Bundle.main
cp "$ROOT/Sources/Coda/Resources/PrivacyInfo.xcprivacy" "$APP_BUNDLE/Contents/Resources/"
for lproj in "$ROOT"/Sources/Coda/Resources/*.lproj; do
  [ -d "$lproj" ] && cp -R "$lproj" "$APP_BUNDLE/Contents/Resources/"
done

# SwiftPM resource bundles (if any).
find "$BIN_PATH" -maxdepth 1 -name '*.bundle' -not -name '*Tests*' -print0 |
  while IFS= read -r -d '' bundle; do
    cp -R "$bundle" "$APP_BUNDLE/Contents/Resources/"
  done

# App icon: compile the Icon Composer bundle into Assets.car and keep the
# source bundle alongside for Liquid Glass light/dark rendering on macOS 26.
ICON_SOURCE="$ROOT/AppIcon.icon"
if [ -d "$ICON_SOURCE" ]; then
  cp -R "$ICON_SOURCE" "$APP_BUNDLE/Contents/Resources/AppIcon.icon"
  # Share the collection and player glyphs with the iPad app.
  SHARED_ASSETS="$BUILD_DIR/SharedAssets.xcassets"
  mkdir -p "$SHARED_ASSETS"
  for asset in CollectionStar FavoriteHeart FavoriteHeartFilled HeartPulse PlaylistAdd PlaylistClose PlaylistConfirm LyricsLanguages LyricsRomaji LyricsTimingEarlier LyricsTimingReset LyricsTimingLater; do
    if [ -d "$ROOT/ios/CodaIOS/Assets.xcassets/$asset.imageset" ]; then
      cp -R "$ROOT/ios/CodaIOS/Assets.xcassets/$asset.imageset" "$SHARED_ASSETS/"
    fi
  done
  xcrun actool "$ICON_SOURCE" "$SHARED_ASSETS" \
    --compile "$APP_BUNDLE/Contents/Resources" \
    --notices --warnings --errors \
    --output-partial-info-plist "$BUILD_DIR/icon-partial.plist" \
    --app-icon AppIcon \
    --enable-on-demand-resources NO \
    --development-region zh-Hans \
    --target-device mac \
    --minimum-deployment-target 15.0 \
    --platform macosx >/dev/null
  if [ ! -f "$APP_BUNDLE/Contents/Resources/Assets.car" ]; then
    echo "ERROR: actool did not produce Assets.car" >&2
    exit 1
  fi
fi

printf 'APPL????' > "$APP_BUNDLE/Contents/PkgInfo"

GIT_COMMIT="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"

cat > "$APP_BUNDLE/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key><string>zh-Hans</string>
    <key>CFBundleLocalizations</key>
    <array>
        <string>zh-Hans</string>
        <string>en</string>
    </array>
    <key>CFBundleExecutable</key><string>$APP_NAME_XML</string>
    <key>CFBundleIconName</key><string>AppIcon</string>
    <key>CFBundleIcons</key>
    <dict>
        <key>CFBundlePrimaryIcon</key>
        <dict>
            <key>CFBundleIconName</key><string>AppIcon</string>
        </dict>
    </dict>
    <key>CFBundleIdentifier</key><string>$BUNDLE_ID_XML</string>
    <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
    <key>CFBundleName</key><string>$APP_NAME_XML</string>
    <key>CFBundleDisplayName</key><string>$APP_NAME_XML</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>$MARKETING_VERSION</string>
    <key>CFBundleVersion</key><string>$BUILD_NUMBER</string>
    <key>LSApplicationCategoryType</key><string>public.app-category.music</string>
    <key>LSMinimumSystemVersion</key><string>15.0</string>
    <key>NSHumanReadableCopyright</key><string>© 2026 imun contributors; based on Kumone © 2026 missuo</string>
    <key>NSPrincipalClass</key><string>NSApplication</string>
    <key>NSHighResolutionCapable</key><true/>
    <key>NSAppTransportSecurity</key>
    <dict>
        <key>NSAllowsArbitraryLoads</key><true/>
    </dict>
    <key>CodaGitCommit</key><string>$GIT_COMMIT</string>
    <key>SUFeedURL</key><string>$SPARKLE_FEED_URL_XML</string>
    <key>SUPublicEDKey</key><string>$SPARKLE_PUBLIC_ED_KEY_XML</string>
    <key>SUEnableAutomaticChecks</key><false/>
    <key>CodaReleaseRepository</key><string>$REPO_XML</string>
    <key>CodaDeveloperName</key><string>$DEVELOPER_NAME_XML</string>
</dict>
</plist>
PLIST

if [ -n "${ARCHES:-}" ]; then
  echo "Binary architectures: $(lipo -archs "$APP_BUNDLE/Contents/MacOS/$APP_NAME")"
fi

# Sparkle must remain completely unconfigured until the owner's key is supplied.
if [ -z "$SPARKLE_PUBLIC_ED_KEY" ]; then
  /usr/libexec/PlistBuddy -c 'Delete :SUFeedURL' "$APP_BUNDLE/Contents/Info.plist"
  /usr/libexec/PlistBuddy -c 'Delete :SUPublicEDKey' "$APP_BUNDLE/Contents/Info.plist"
fi
# Include attribution and license texts in distributed bundles.
cp "$ROOT/LICENSE" "$ROOT/COPYING" "$APP_BUNDLE/Contents/Resources/"
cp -R "$ROOT/ThirdPartyNotices" "$APP_BUNDLE/Contents/Resources/"
xattr -cr "$APP_BUNDLE" 2>/dev/null || true
# A failed ad-hoc signature is a failed build: swallowing it
# reported "Built" for a bundle macOS would refuse to launch.
codesign --force --sign - "$APP_BUNDLE" >/dev/null

echo "Built $APP_BUNDLE ($CONF, $GIT_COMMIT)"
