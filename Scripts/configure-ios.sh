#!/usr/bin/env bash
#
# configure-ios.sh — select which capabilities the iOS build ships with.
#
# The switch lives entirely in xcconfig: this script writes (or removes) a small
# untracked overlay that Config/Shared.xcconfig picks up via `#include?`. It never
# touches ios/CodaIOS.xcodeproj, so toggling CarPlay leaves the tracked Xcode
# project byte-identical and produces no diff to review.
#
# CarPlay is opt-in because `com.apple.developer.carplay-audio` is a restricted
# entitlement: Apple grants it per App ID after a separate CarPlay application.
# Building an unapproved app with it in the entitlements fails to sign with
#   "Entitlement com.apple.developer.carplay-audio not found and could not be
#    included in profile."
# so the default configuration — the one CI and every contributor gets — ships
# neither the entitlement nor the CarPlay scene declaration.
#
# Usage:
#   Scripts/configure-ios.sh            # default build, CarPlay off
#   Scripts/configure-ios.sh --carplay  # CarPlay overlay on
#
# Prefer the Makefile wrappers: `make configure` / `make configure-carplay`.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_DIR="$REPO_ROOT/Sources/iOS&iPadOS/Config"
GENERATED_DIR="$CONFIG_DIR/Generated"
OVERLAY_XCCONFIG="$CONFIG_DIR/CarPlay.local.xcconfig"

BASE_INFOPLIST="$CONFIG_DIR/Info.plist"
BASE_ENTITLEMENTS="$CONFIG_DIR/CodaIOS.entitlements"
CARPLAY_INFOPLIST="$GENERATED_DIR/Info-CarPlay.plist"
CARPLAY_ENTITLEMENTS="$GENERATED_DIR/CodaIOS-CarPlay.entitlements"

PLISTBUDDY=/usr/libexec/PlistBuddy
CARPLAY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --carplay) CARPLAY=1 ;;
    --no-carplay) CARPLAY=0 ;;
    -h|--help) sed -n '2,20p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "error: unknown argument '$1'" >&2; exit 2 ;;
  esac
  shift
done

# The generated overlay is derived from the checked-in base files on every run, so the
# two never drift apart: edit Config/Info.plist and the CarPlay copy picks the change up
# at the next `make configure-carplay`.
# Add-or-Set: if the base plist ever gains one of these keys
# itself, a bare Add failed mid-generation and left the old
# overlay pointing at half-generated files.
plist_put() { # file key type value
  "$PLISTBUDDY" -c "Set :$2 $4" "$1" >/dev/null 2>&1 \
    || "$PLISTBUDDY" -c "Add :$2 $3 $4" "$1" >/dev/null
}

generate_carplay_overlay() {
  mkdir -p "$GENERATED_DIR"

  # --- Info.plist: base + UISupportsCarPlay + the CarPlay template scene ---
  cp "$BASE_INFOPLIST" "$CARPLAY_INFOPLIST"

  # CarPlaySceneDelegate lives in the app target, so the delegate class name must be
  # module-qualified; $(PRODUCT_MODULE_NAME) is expanded by the Info.plist preprocessor
  # at build time.
  plist_put "$CARPLAY_INFOPLIST" UISupportsCarPlay bool true
  plist_put "$CARPLAY_INFOPLIST" UIApplicationSceneManifest dict ""
  plist_put "$CARPLAY_INFOPLIST" \
    UIApplicationSceneManifest:UIApplicationSupportsMultipleScenes bool true
  plist_put "$CARPLAY_INFOPLIST" \
    UIApplicationSceneManifest:UISceneConfigurations dict ""
  plist_put "$CARPLAY_INFOPLIST" \
    UIApplicationSceneManifest:UISceneConfigurations:CPTemplateApplicationSceneSessionRoleApplication array ""
  # The scene entry is rebuilt, not merged: a stale entry 0
  # from the base would otherwise keep its old delegate.
  # Every stale entry, not just entry 0: entries 1.. kept
  # their old delegates as extra CarPlay scenes.
  # Delete until PlistBuddy refuses (array empty); the old
  # 32-iteration cap left stale scenes 33+ in place.
  for _ in $(seq 1 4096); do
    "$PLISTBUDDY" -c "Delete :UIApplicationSceneManifest:UISceneConfigurations:CPTemplateApplicationSceneSessionRoleApplication:0" \
      "$CARPLAY_INFOPLIST" >/dev/null 2>&1 || break
  done
  "$PLISTBUDDY" \
    -c "Add :UIApplicationSceneManifest:UISceneConfigurations:CPTemplateApplicationSceneSessionRoleApplication:0 dict" \
    -c "Add :UIApplicationSceneManifest:UISceneConfigurations:CPTemplateApplicationSceneSessionRoleApplication:0:UISceneConfigurationName string CarPlay" \
    -c "Add :UIApplicationSceneManifest:UISceneConfigurations:CPTemplateApplicationSceneSessionRoleApplication:0:UISceneClassName string CPTemplateApplicationScene" \
    -c "Add :UIApplicationSceneManifest:UISceneConfigurations:CPTemplateApplicationSceneSessionRoleApplication:0:UISceneDelegateClassName string \$(PRODUCT_MODULE_NAME).CarPlaySceneDelegate" \
    "$CARPLAY_INFOPLIST" >/dev/null

  # --- Entitlements: base + the CarPlay audio entitlement ---
  cp "$BASE_ENTITLEMENTS" "$CARPLAY_ENTITLEMENTS"
  plist_put "$CARPLAY_ENTITLEMENTS" \
    com.apple.developer.carplay-audio bool true

  # --- The xcconfig overlay that repoints the build at both generated files ---
  # Written last and atomically: a failure above must not
  # leave an overlay pointing at half-generated files.
  # Unique temp name: two concurrent configure runs shared
  # the fixed .tmp and mv'd each other's half-written file.
  OVERLAY_TMP="$(mktemp "$OVERLAY_XCCONFIG.tmp.XXXXXX")"
  trap 'rm -f "$OVERLAY_TMP"' EXIT
  cat > "$OVERLAY_TMP" <<'EOF'
// CarPlay.local.xcconfig — GENERATED by Scripts/configure-ios.sh --carplay.
// Not tracked by git. Delete it (or run `make configure`) to return to a
// default, CarPlay-free build.
CODA_INFOPLIST_FILE = $(CODA_IOS_CONFIG_DIR)/Generated/Info-CarPlay.plist
CODA_ENTITLEMENTS_FILE = $(CODA_IOS_CONFIG_DIR)/Generated/CodaIOS-CarPlay.entitlements
EOF
  mv "$OVERLAY_TMP" "$OVERLAY_XCCONFIG"
  trap - EXIT
}

if [ "$CARPLAY" -eq 1 ]; then
  generate_carplay_overlay
else
  rm -f "$OVERLAY_XCCONFIG"
  rm -rf "$GENERATED_DIR"
fi

if [ "$CARPLAY" -eq 1 ]; then
  cat <<'EOF'
✅ Configured CodaIOS with CarPlay ENABLED.

Signing this build needs the CarPlay (Audio) capability on your App ID:
  1. Enable CarPlay (Audio) for the App ID at
     https://developer.apple.com/account/resources/identifiers/list
     (requires an approved CarPlay request: https://developer.apple.com/carplay/)
  2. Regenerate / re-download the provisioning profile
  3. Build and run on a device, then connect to CarPlay or the CarPlay Simulator
     (Xcode ▸ Open Developer Tool ▸ Simulator, I/O ▸ External Displays ▸ CarPlay)

Run `make configure` to switch back to a CarPlay-free build.
EOF
else
  echo "✅ Configured CodaIOS (default: CarPlay disabled)."
fi
