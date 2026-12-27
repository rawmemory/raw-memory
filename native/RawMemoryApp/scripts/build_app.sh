#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_SRC_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="$(cd "${APP_SRC_DIR}/../.." && pwd)"

APP_NAME="Raw Memory"
EXECUTABLE_NAME="RawMemoryApp"
BUNDLE_ID="${RAW_MEMORY_BUNDLE_ID:-app.rawmemory.desktop}"
VERSION="${RAW_MEMORY_APP_VERSION:-0.5.0}"
DMG_VERSION="${RAW_MEMORY_DMG_VERSION:-0.5.0-beta.11}"
BUILD_NUM="${RAW_MEMORY_BUILD_NUM:-5011}"
OUT_DIR="${RAW_MEMORY_APP_OUT_DIR:-${REPO_ROOT}/dist/deliverables/macos-app}"
MAKE_DMG=0
STANDALONE=0
ICONSET_PARENT=""
STAGE_DIR=""

cleanup_tmp_dirs() {
  if [[ -n "${ICONSET_PARENT}" && -d "${ICONSET_PARENT}" ]]; then
    rm -rf "${ICONSET_PARENT}"
  fi
  if [[ -n "${STAGE_DIR}" && -d "${STAGE_DIR}" ]]; then
    rm -rf "${STAGE_DIR}"
  fi
}
trap cleanup_tmp_dirs EXIT INT TERM

for arg in "$@"; do
  case "$arg" in
    --dmg) MAKE_DMG=1 ;;
    --standalone) STANDALONE=1 ;;
    --out-dir=) echo "A non-empty output directory is required." >&2; exit 2 ;;
    --out-dir=*) OUT_DIR="${arg#*=}" ;;
    *) echo "Unknown build option: $arg" >&2; exit 2 ;;
  esac
done

if [[ "$STANDALONE" -eq 1 ]]; then
  if [[ "$(uname -m)" != "arm64" || "${SIGN_IDENTITY:--}" != "-" ]]; then
    echo "Standalone preview requires Apple silicon and ad-hoc signing." >&2
    exit 1
  fi
  APP_NAME="Raw Memory Preview"
  BUNDLE_ID="app.rawmemory.desktop.preview"
  OUT_DIR="${OUT_DIR}/standalone"
fi

echo "[RawMemoryApp] Building Swift release binary..."
(cd "${APP_SRC_DIR}" && swift build -c release)
BIN_DIR="$(cd "${APP_SRC_DIR}" && swift build -c release --show-bin-path)"
BIN_PATH="${BIN_DIR}/${EXECUTABLE_NAME}"
if [[ ! -x "${BIN_PATH}" ]]; then
  echo "[RawMemoryApp] ERROR: Built executable not found at ${BIN_PATH}" >&2
  exit 1
fi

APP_BUNDLE="${OUT_DIR}/${APP_NAME}.app"
CONTENTS="${APP_BUNDLE}/Contents"
MACOS_DIR="${CONTENTS}/MacOS"
RES_DIR="${CONTENTS}/Resources"

rm -rf "${APP_BUNDLE}"
mkdir -p "${MACOS_DIR}" "${RES_DIR}"
cp "${BIN_PATH}" "${MACOS_DIR}/${EXECUTABLE_NAME}"
chmod 755 "${MACOS_DIR}/${EXECUTABLE_NAME}"

# Sanitize only the packaged copy before signing. SwiftPM may embed an absolute
# search path to the build Mac's mounted Xcode in addition to /usr/lib/swift.
PACKAGED_BIN="${MACOS_DIR}/${EXECUTABLE_NAME}"
/usr/bin/strip -S "$PACKAGED_BIN"
RPATHS="$(/usr/bin/otool -l "$PACKAGED_BIN" | /usr/bin/awk '
  $1 == "cmd" { rpath = ($2 == "LC_RPATH") }
  rpath && $1 == "path" {
    sub(/^[[:space:]]*path /, ""); sub(/ \(offset [0-9]+\)$/, "")
    print; rpath = 0
  }
')"
while IFS= read -r path; do
  case "$path" in
    /*/XcodeDefault.xctoolchain/usr/lib/swift*/macosx)
      /usr/bin/install_name_tool -delete_rpath "$path" "$PACKAGED_BIN" ;;
  esac
done <<< "$RPATHS"
if LC_ALL=C /usr/bin/grep -aFq -- "$REPO_ROOT/" "$PACKAGED_BIN"; then
  echo "[RawMemoryApp] Refusing to package an executable containing the checkout path." >&2
  exit 1
fi

# Generate macOS AppIcon.icns from official brand icon if present
BRAND_DIR="${REPO_ROOT}/assets/brand"
ICON_SRC="${BRAND_DIR}/raw-memory-macos-1024.png"
if [[ -f "${ICON_SRC}" ]]; then
  ICONSET_PARENT="$(mktemp -d)"
  ICONSET_TMP="${ICONSET_PARENT}/AppIcon.iconset"
  mkdir -p "${ICONSET_TMP}"
  for sz in 16 32 128 256 512; do
    sips -z "${sz}" "${sz}" "${ICON_SRC}" --out "${ICONSET_TMP}/icon_${sz}x${sz}.png" >/dev/null
    sz2=$((sz * 2))
    sips -z "${sz2}" "${sz2}" "${ICON_SRC}" --out "${ICONSET_TMP}/icon_${sz}x${sz}@2x.png" >/dev/null
  done
  iconutil -c icns "${ICONSET_TMP}" -o "${RES_DIR}/AppIcon.icns"
  rm -rf "${ICONSET_PARENT}"
  ICONSET_PARENT=""
fi

# Copy menu bar template icons
if [[ -f "${BRAND_DIR}/raw-memory-menubar-22.png" ]]; then
  cp "${BRAND_DIR}/raw-memory-menubar-22.png" "${RES_DIR}/menubar.png"
fi
if [[ -f "${BRAND_DIR}/raw-memory-menubar-44.png" ]]; then
  cp "${BRAND_DIR}/raw-memory-menubar-44.png" "${RES_DIR}/menubar@2x.png"
fi

cat > "${CONTENTS}/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleDisplayName</key>
  <string>${APP_NAME}</string>
  <key>CFBundleExecutable</key>
  <string>${EXECUTABLE_NAME}</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>${BUNDLE_ID}</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>${APP_NAME}</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${VERSION}</string>
  <key>CFBundleVersion</key>
  <string>${BUILD_NUM}</string>
  <key>LSMinimumSystemVersion</key>
  <string>14.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
  <key>NSLocalNetworkUsageDescription</key>
  <string>Raw Memory 需要访问本机 127.0.0.1:8765 工作台与上下文引擎。</string>
  <key>NSCalendarsFullAccessUsageDescription</key>
  <string>读取日程需要完全访问权限。Raw Memory 不修改日历。手动连接的本机助手可检索新日程，云模型服务商可能收到检索片段。</string>
  <key>NSCalendarsUsageDescription</key>
  <string>Raw Memory 只读取日程，不修改日历。手动连接的本机助手可检索新日程，云模型服务商可能收到检索片段。</string>
  <key>NSRemindersFullAccessUsageDescription</key>
  <string>读取未完成的提醒需要完全访问权限。Raw Memory 不修改待办。手动连接的本机助手可检索新提醒，云模型服务商可能收到检索片段。</string>
  <key>NSRemindersUsageDescription</key>
  <string>Raw Memory 只读取未完成的提醒，不修改待办。手动连接的本机助手可检索新提醒，云模型服务商可能收到检索片段。</string>
  <key>NSAppleEventsUsageDescription</key>
  <string>Raw Memory 需要通过 macOS 系统自动化接口只读同步您启用的本地应用上下文。</string>
</dict>
</plist>
EOF

if [[ "$STANDALONE" -eq 1 ]]; then
  /usr/bin/plutil -insert RawMemoryEmbeddedEngine -bool YES "${CONTENTS}/Info.plist"
  /usr/bin/plutil -insert RawMemoryInstallationCheck -integer 1 "${CONTENTS}/Info.plist"
  (
    cd "${REPO_ROOT}"
    PYTHON="$(uv python find --no-project --system --managed-python 3.12)"
    "$PYTHON" -IB "${SCRIPT_DIR}/bundle_runtime.py" "${APP_BUNDLE}"
  )
fi

# Hardened-Runtime TCC entitlements (required so macOS tccd allows EventKit / AppleEvents)
ENTITLEMENTS_PATH="${APP_SRC_DIR}/RawMemoryApp.entitlements"
if [[ ! -f "${ENTITLEMENTS_PATH}" ]]; then
  echo "[RawMemoryApp] ERROR: Missing entitlements plist at ${ENTITLEMENTS_PATH}" >&2
  exit 1
fi
plutil -lint "${ENTITLEMENTS_PATH}" >/dev/null

# Sign nested Mach-O binaries and nested code bundles deepest-first (inside-out)
# without propagating top-level TCC entitlements to helper code (replaces deprecated --deep).
sign_nested_code_inside_out() {
  local bundle_contents="$1"
  local main_exec="$2"
  local sign_id="$3"
  local sign_mode="$4"

  local nested_bin=""
  local magic=""
  while IFS= read -r -d '' nested_bin; do
    [[ "${nested_bin}" == "${main_exec}" ]] && continue
    magic="$(LC_ALL=C od -An -tx1 -N4 "${nested_bin}" 2>/dev/null | tr -d ' \n')"
    case "${magic}" in
      cffaedfe|feedfacf|cefaedfe|feedface|cafebabe|bebafeca|cafebabf|bfbafeca)
        if [[ "${sign_mode}" == "release" ]]; then
          codesign --force --timestamp --options runtime --sign "${sign_id}" "${nested_bin}"
        else
          codesign --force --sign "${sign_id}" "${nested_bin}"
        fi
        ;;
    esac
  done < <(find "${bundle_contents}" -depth -type f ! -type l -print0)

  local nested_bundle=""
  while IFS= read -r -d '' nested_bundle; do
    if [[ "${sign_mode}" == "release" ]]; then
      codesign --force --timestamp --options runtime --sign "${sign_id}" "${nested_bundle}"
    else
      codesign --force --sign "${sign_id}" "${nested_bundle}"
    fi
  done < <(find "${bundle_contents}" -depth \( -name "*.xpc" -o -name "*.appex" -o -name "*.framework" -o -name "*.app" \) -type d ! -type l -print0)
}

# Code signing: default to ad-hoc "-" unless SIGN_IDENTITY is explicitly set by release tooling
IDENTITY="${SIGN_IDENTITY:--}"
if [[ "${STANDALONE}" -eq 1 ]]; then
  # Nested runtime binaries are already individually ad-hoc signed without entitlements by
  # bundle_runtime.py; sign only the top-level .app bundle with entitlements (never --deep).
  echo "[RawMemoryApp] Signing standalone preview ad-hoc (-) with entitlements"
  codesign --force --entitlements "${ENTITLEMENTS_PATH}" --sign - "${APP_BUNDLE}"
elif [[ -n "${IDENTITY}" && "${IDENTITY}" != "-" ]]; then
  echo "[RawMemoryApp] Signing with identity: ${IDENTITY}"
  sign_nested_code_inside_out "${CONTENTS}" "${MACOS_DIR}/${EXECUTABLE_NAME}" "${IDENTITY}" "release"
  codesign --force --timestamp --options runtime --entitlements "${ENTITLEMENTS_PATH}" --sign "${IDENTITY}" "${APP_BUNDLE}"
else
  echo "[RawMemoryApp] Signing ad-hoc (-)"
  sign_nested_code_inside_out "${CONTENTS}" "${MACOS_DIR}/${EXECUTABLE_NAME}" "-" "adhoc"
  codesign --force --entitlements "${ENTITLEMENTS_PATH}" --sign - "${APP_BUNDLE}"
fi

codesign --verify --deep --strict "${APP_BUNDLE}"
EMBEDDED_ENTITLEMENTS="$(codesign -d --entitlements - --xml "${APP_BUNDLE}" 2>/dev/null || codesign -d --entitlements :- "${APP_BUNDLE}" 2>/dev/null || true)"
if [[ "${EMBEDDED_ENTITLEMENTS}" != *"com.apple.security.personal-information.calendars"* ]]; then
  echo "[RawMemoryApp] ERROR: Signed bundle missing required calendar entitlement" >&2
  exit 1
fi
if [[ "${EMBEDDED_ENTITLEMENTS}" != *"com.apple.security.automation.apple-events"* ]]; then
  echo "[RawMemoryApp] ERROR: Signed bundle missing required AppleEvents entitlement" >&2
  exit 1
fi
echo "[RawMemoryApp] Built & verified: ${APP_BUNDLE}"

if [[ "${MAKE_DMG}" -eq 1 ]]; then
  ARCH="$(uname -m)"
  DMG_NAME="RawMemory-v${DMG_VERSION}-darwin-${ARCH}.dmg"
  if [[ "$STANDALONE" -eq 1 ]]; then
    DMG_NAME="RawMemory-Preview-${ARCH}.dmg"
  fi
  DMG_PATH="${OUT_DIR}/${DMG_NAME}"
  STAGE_DIR="$(mktemp -d)"
  cp -R "${APP_BUNDLE}" "${STAGE_DIR}/"
  ln -s /Applications "${STAGE_DIR}/Applications"
  rm -f "${DMG_PATH}"
  hdiutil create -volname "${APP_NAME}" -srcfolder "${STAGE_DIR}" -ov -format UDZO "${DMG_PATH}" >/dev/null
  rm -rf "${STAGE_DIR}"
  STAGE_DIR=""
  shasum -a 256 "${DMG_PATH}" | awk '{print $1 "  '"${DMG_NAME}"'"}' > "${DMG_PATH}.sha256"
  echo "[RawMemoryApp] Packaged DMG: ${DMG_PATH}"
fi
