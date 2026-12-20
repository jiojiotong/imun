#!/usr/bin/env bash
# Generates the AltStore / SideStore source JSON for a release.
#
#   BUILD_NUMBER=<CFBundleVersion> \
#     Scripts/altstore-source.sh <version> <ipa-path> <notes.md> > dist/altstore.json
#
# The JSON is published as a release asset, so the URL users add to AltStore —
# .../releases/latest/download/altstore.json — is a permalink that always
# resolves to the newest release, the same trick Scripts/build-app.sh uses for
# the Sparkle feed. So users add the source once and AltStore picks up every
# later release on its own, which is why this file lists only the version being
# published.
#
# <ipa-path> must be the packaged IPA: the file's exact byte size goes into the
# source as the version's `size`, and AltStore holds the download to it. Both
# <version> and BUILD_NUMBER have to match the IPA's CFBundleShortVersionString
# and CFBundleVersion, so publishers pass the same values the build was made
# with (a mismatch makes AltStore offer an update the user already has).
#
# Field reference: https://faq.altstore.io/developers/make-a-source
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if [ $# -gt 3 ]; then
  echo "usage: BUILD_NUMBER=<n> $(basename "$0") <version> <ipa-path> <notes.md>" >&2
  exit 1
fi
VERSION="${1:-}"
IPA="${2:-}"
NOTES="${3:-}"
if [ -z "$VERSION" ] || [ -z "$IPA" ] || [ -z "$NOTES" ]; then
  echo "usage: BUILD_NUMBER=<n> $(basename "$0") <version> <ipa-path> <notes.md>" >&2
  exit 1
fi
if [ -z "${BUILD_NUMBER:-}" ]; then
  echo "ERROR: set BUILD_NUMBER to the CFBundleVersion of the IPA" >&2
  echo "       (CI does this with git rev-list --count HEAD)" >&2
  exit 1
fi

if ! printf '%s' "$VERSION" | grep -Eq '^[0-9]+(\.[0-9]+)*$'; then
  echo "ERROR: version '$VERSION' is not a dotted version" >&2; exit 1
fi
case "$BUILD_NUMBER" in
  *[!0-9]*|'') echo "ERROR: BUILD_NUMBER '$BUILD_NUMBER' is not a number" >&2; exit 1 ;;
esac
[ -f "$IPA" ] || { echo "ERROR: no IPA at $IPA" >&2; exit 1; }
[ -s "$NOTES" ] || { echo "ERROR: release notes at $NOTES are missing or empty" >&2; exit 1; }

# The catalogue entry has to match the built app — AltStore checks the bundle
# identifier and hides versions the device cannot run — so read both from the
# file that defines them for the build rather than from a copy that can drift.
XCCONFIG="$ROOT/Sources/iOS&iPadOS/Config/Shared.xcconfig"
# Split on the FIRST '=' only: the old field-split truncated
# a value containing '=' or spaces at the first separator.
setting() { awk -v key="$1" '$1 == key && $2 == "=" { sub(/^[^=]*=[[:space:]]*/, ""); sub(/[[:space:]]*$/, ""); print; exit }' "$XCCONFIG"; }
source "$ROOT/Scripts/app-identity.sh"
MIN_OS="$(setting IPHONEOS_DEPLOYMENT_TARGET)"
[ -n "$BUNDLE_ID" ] || { echo "ERROR: no PRODUCT_BUNDLE_IDENTIFIER in $XCCONFIG" >&2; exit 1; }
[ -n "$MIN_OS" ] || { echo "ERROR: no IPHONEOS_DEPLOYMENT_TARGET in $XCCONFIG" >&2; exit 1; }

REPO="${GITHUB_REPOSITORY:-$REPO}"
# An override that is not owner/name minted download/icon
# URLs AltStore could never fetch, published as a valid
# source; same for a non-dotted MIN_OS from the xcconfig.
if ! printf '%s' "$REPO" | grep -Eq '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'; then
  echo "ERROR: repository '$REPO' is not owner/name" >&2; exit 1
fi
if ! printf '%s' "$MIN_OS" | grep -Eq '^[0-9]+(\.[0-9]+)*$'; then
  echo "ERROR: IPHONEOS_DEPLOYMENT_TARGET '$MIN_OS' is not a dotted version" >&2; exit 1
fi
RELEASE_BASE="https://github.com/$REPO/releases/download/v$VERSION"
ICON_URL="https://raw.githubusercontent.com/$REPO/main/docs/assets/icon.png"
TINT="#EC4949" # Theme.accent — Sources/Coda/DesignSystem/Theme.swift
SIZE="$(wc -c < "$IPA" | tr -d '[:space:]')"
DATE="$(date -u +%Y-%m-%d)"
# Every interpolated field is JSON-escaped: a quote or
# backslash in the IPA filename / developer name / repo
# produced invalid source JSON AltStore refused wholesale.
json_escape() {
  # Walk bytes like the notes escaper below: the old gsub
  # version let other control characters (\x01 in a repo or
  # developer name) through into invalid JSON.
  printf '%s' "$1" | LC_ALL=C awk '
    function esc(s,   out, i, c) {
      out = ""
      for (i = 1; i <= length(s); i++) {
        c = substr(s, i, 1)
        if      (c == "\\") out = out "\\\\"
        else if (c == "\"") out = out "\\\""
        else if (c == "\t") out = out "\\t"
        else if (c == "\r") out = out "\\r"
        else if (c < " ") { code = index("\001\002\003\004\005\006\007\010\011\013\014\015\016\017\020\021\022\023\024\025\026\027\030\031\032\033\034\035\036\037", c); out = out sprintf("\\u%04x", code >= 10 ? code + 1 : code) }
        else                out = out c
      }
      return out
    }
    BEGIN { ORS = "" }
    { if (NR > 1) printf "\\n"; print esc($0) }'
}
# The IPA filename rides in a URL: a space or + in it made
# downloadURL unusable as written (JSON escaping is not
# URL encoding).
url_encode() {
  local text="$1" out="" i c
  local LC_ALL=C
  for ((i = 0; i < ${#text}; i++)); do
    c="${text:i:1}"
    case "$c" in
      [A-Za-z0-9._~-]) out+="$c" ;;
      *) printf -v c '%%%02X' "'$c"; out+="$c" ;;
    esac
  done
  printf '%s' "$out"
}
REPO_JSON="$(json_escape "$REPO")"
BUNDLE_ID_JSON="$(json_escape "$BUNDLE_ID")"
DEVELOPER_NAME_JSON="$(json_escape "$DEVELOPER_NAME")"
MIN_OS_JSON="$(json_escape "$MIN_OS")"
IPA_NAME_JSON="$(json_escape "$(url_encode "$(basename "$IPA")")")"
ICON_URL_JSON="$(json_escape "$ICON_URL")"
RELEASE_BASE_JSON="$(json_escape "$RELEASE_BASE")"

# Escape the release notes into a one-line JSON string. This walks the string
# instead of using gsub(): in a gsub() replacement a backslash is an escape in
# its own right, so the very character we are trying to emit needs a different
# number of source backslashes depending on the awk implementation.
NOTES_JSON="$(
  LC_ALL=C awk '
    function esc(s,   out, i, c) {
      out = ""
      for (i = 1; i <= length(s); i++) {
        c = substr(s, i, 1)
        if      (c == "\\") out = out "\\\\"
        else if (c == "\"") out = out "\\\""
        else if (c == "\t") out = out "\\t"
        else if (c == "\r") out = out "\\r"
        else if (c < " ") { code = index("\001\002\003\004\005\006\007\010\011\013\014\015\016\017\020\021\022\023\024\025\026\027\030\031\032\033\034\035\036\037", c); out = out sprintf("\\u%04x", code >= 10 ? code + 1 : code) }
        else                out = out c
      }
      return out
    }
    BEGIN { printf "\"" }
    { printf "%s%s", (NR > 1 ? "\\n" : ""), esc($0) }
    END { printf "\"" }
  ' "$NOTES"
)"

cat <<JSON
{
  "name": "imun",
  "subtitle": "多平台原生音乐客户端 · Native music client",
  "description": "imun 是独立维护的原生音乐客户端，支持网易云音乐、QQ 音乐、酷狗音乐与汽水音乐，各平台能力不同。iOS IPA 未签名，需通过适用的侧载签名工具安装。\n\nAn independently maintained native music client for NetEase Cloud Music, QQ Music, KuGou and Qishui. Service capabilities vary. The iOS IPA requires signing before installation.",
  "iconURL": "$ICON_URL_JSON",
  "website": "https://github.com/$REPO_JSON",
  "tintColor": "$TINT",
  "featuredApps": ["$BUNDLE_ID_JSON"],
  "apps": [
    {
      "name": "imun",
      "bundleIdentifier": "$BUNDLE_ID_JSON",
      "developerName": "$DEVELOPER_NAME_JSON",
      "subtitle": "多平台原生音乐客户端 · Native music client",
      "localizedDescription": "原生播放、歌词、歌单与多平台账号管理，各音乐服务支持的功能不同。安装前需对 IPA 签名。\n\nNative playback, lyrics, playlists and multi-provider account management. Sign the IPA with an applicable sideloading tool before installation.",
      "iconURL": "$ICON_URL_JSON",
      "tintColor": "$TINT",
      "category": "entertainment",
      "versions": [
        {
          "version": "$VERSION",
          "buildVersion": "$BUILD_NUMBER",
          "marketingVersion": "$VERSION",
          "date": "$DATE",
          "localizedDescription": $NOTES_JSON,
          "downloadURL": "$RELEASE_BASE_JSON/$IPA_NAME_JSON",
          "size": $SIZE,
          "minOSVersion": "$MIN_OS_JSON"
        }
      ],
      "appPermissions": {
        "entitlements": [],
        "privacy": {}
      }
    }
  ]
}
JSON
