#!/usr/bin/env bash
# Raw Memory · All-in-One Core Beta Installer (macOS)
# Usage:
#   Verify the installer first. See docs/AGENT_INSTALL.md.
#   bash install-beta.sh --local-dir ./release-staging/v0.5.0-beta.11/assets
#
# Compatible with macOS default Bash 3.2+. Never touches or deletes existing user memory data.

set -euo pipefail

RELEASE_REPO="${RAWMEMORY_RELEASE_REPO:-rawmemory/raw-memory}"
DEFAULT_RELEASE_TAG="v0.5.0-beta.11"
RELEASE_TAG="${RAWMEMORY_RELEASE_TAG:-${DEFAULT_RELEASE_TAG}}"
BASE_URL="${RAWMEMORY_BASE_URL:-https://github.com/${RELEASE_REPO}/releases/download/${RELEASE_TAG}}"
BASE_URL_EXPLICIT=0
if [ -n "${RAWMEMORY_BASE_URL:-}" ]; then
  BASE_URL="${BASE_URL%/}"
  BASE_URL_EXPLICIT=1
fi
FALLBACK_EXPLICIT=0
if [ -n "${RAWMEMORY_FALLBACK_BASE_URL+x}" ]; then FALLBACK_EXPLICIT=1; fi
FALLBACK_BASE_URL="${RAWMEMORY_FALLBACK_BASE_URL-https://rawmemory.app/install-assets}"
FALLBACK_BASE_URL="${FALLBACK_BASE_URL%/}"
if [ "$FALLBACK_EXPLICIT" -eq 0 ] && { [ "$RELEASE_TAG" != "$DEFAULT_RELEASE_TAG" ] || [ "$BASE_URL_EXPLICIT" -eq 1 ]; }; then
  FALLBACK_BASE_URL=""
fi
LOCAL_DIR=""
WHEELHOUSE=""
DATA_DIR="${CONTEXT_HUB_DATA_DIR:-$HOME/.local/share/context-hub-v2}"
APPS_DIR="${RAWMEMORY_APPS_DIR:-/Applications}"
APPS_DIR_CUSTOM=0
if [ -n "${RAWMEMORY_APPS_DIR:-}" ]; then APPS_DIR_CUSTOM=1; fi
BIN_DIR="${RAWMEMORY_BIN_DIR:-$HOME/.local/bin}"
SKIP_CLIP=0
SKIP_SKILL=0
NO_LAUNCH=0
DRY_RUN=0
# PyPI release metadata https://pypi.org/pypi/uv/0.14.0/json
# Pin both the downloaded wheel and the extracted executable used on later upgrades.
UV_BOOTSTRAP_VERSION="0.14.0"
UV_BIN=""
UV_MANAGED=0

WHEEL_FILE="context_instrumentality-0.5.0b11-py3-none-any.whl"
LEGACY_MV3_FILE="read-for-agent-mv3-v0.5.0.zip"
MV3_FILE="${RAWMEMORY_MV3_FILE:-${LEGACY_MV3_FILE}}"
DMG_FILE="RawMemory-v0.5.0-beta.11-darwin-arm64.dmg"
CLIP_FILE="Clip-for-Agent-v0.1.5-darwin-arm64.zip"
CLIP_EXPECTED_VERSION="0.1.5"
CLIP_EXPECTED_BUILD="7"
SKILL_FILE="record-for-agent-skill-v0.2.1-beta.2.zip"
DIAG_FILE="diagnostics.sh"

derive_release_filenames() {
  local tag="$1"
  local clean="${tag#v}"
  local pep440="$clean"
  local semver_core=""
  if [[ "$clean" =~ ^([0-9]+\.[0-9]+\.[0-9]+)-beta\.([0-9]+)$ ]]; then
    semver_core="${BASH_REMATCH[1]}"
    pep440="${semver_core}b${BASH_REMATCH[2]}"
  elif [[ "$clean" =~ ^([0-9]+\.[0-9]+\.[0-9]+)-alpha\.([0-9]+)$ ]]; then
    semver_core="${BASH_REMATCH[1]}"
    pep440="${semver_core}a${BASH_REMATCH[2]}"
  elif [[ "$clean" =~ ^([0-9]+\.[0-9]+\.[0-9]+)-rc\.([0-9]+)$ ]]; then
    semver_core="${BASH_REMATCH[1]}"
    pep440="${semver_core}rc${BASH_REMATCH[2]}"
  elif [[ "$clean" =~ ^([0-9]+\.[0-9]+\.[0-9]+) ]]; then
    semver_core="${BASH_REMATCH[1]}"
  fi
  WHEEL_FILE="context_instrumentality-${pep440}-py3-none-any.whl"
  DMG_FILE="RawMemory-${tag}-darwin-arm64.dmg"
  if [ -z "${RAWMEMORY_MV3_FILE:-}" ] && [ -n "$semver_core" ]; then
    MV3_FILE="read-for-agent-mv3-v${semver_core}.zip"
  fi
}

derive_mv3_from_local_manifest() {
  local dir="$1"
  local manifest_path=""
  if [ -n "${RAWMEMORY_MV3_FILE:-}" ]; then
    return 0
  fi
  if [ -f "$dir/MANIFEST.json" ]; then
    manifest_path="$dir/MANIFEST.json"
  elif [ -f "$(dirname "$dir")/MANIFEST.json" ]; then
    manifest_path="$(dirname "$dir")/MANIFEST.json"
  fi
  # The system python3 may dispatch to the developer-tools installer, even in
  # a dry run. Use the same stock Perl runtime required by macOS shasum.
  if [ -n "$manifest_path" ]; then
    local found_mv3=""
    found_mv3="$(/usr/bin/perl -MJSON::PP -MFile::Basename -e '
      open my $input, "<", $ARGV[0] or exit 1;
      local $/;
      my $manifest = decode_json(<$input>);
      for my $item (@{$manifest->{artifacts} || []}) {
        next unless ref($item) eq "HASH" && $item->{kind} eq "browser_mv3_zip" && $item->{path};
        print basename($item->{path});
        last;
      }
    ' -- "$manifest_path" 2>/dev/null || true)"
    if [ -n "$found_mv3" ] && [[ "$found_mv3" =~ ^read-for-agent-mv3-[A-Za-z0-9._-]+\.zip$ ]]; then
      MV3_FILE="$found_mv3"
    fi
  fi
}

usage() {
  cat <<'EOF'
Raw Memory Core Beta Installer (v0.5.0-beta.11)

Options:
  --tag <tag>           Select release assets (default: v0.5.0-beta.11)
                        Use the matching installer or --wheelhouse for other dependency versions.
  --base-url <url>      Custom download base URL
  --local-dir <dir>     Install from local staged assets directory (offline-friendly)
  --wheelhouse <dir>    Use only local dependency wheels with --local-dir (requires uv and Python 3.12)
  --data-dir <dir>      Data & isolated runtime dir (default: ~/.local/share/context-hub-v2)
  --apps-dir <dir>      Target Applications dir (default: /Applications)
  --bin-dir <dir>       CLI symlink dir (default: ~/.local/bin)
  --skip-clip           Do not install Clip for Agent.app
  --skip-skill          Do not stage record-for-agent local audio skill
  --no-launch           Do not launch the app or register background schedules
  --dry-run             Print planned installation steps without writing
  -h, --help            Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --tag)
      [ $# -ge 2 ] || { echo "[error] Option $1 requires a value" >&2; usage >&2; exit 1; }
      RELEASE_TAG="$2"
      if [ "$BASE_URL_EXPLICIT" -eq 0 ]; then
        BASE_URL="https://github.com/${RELEASE_REPO}/releases/download/${RELEASE_TAG}"
      fi
      if [ "$FALLBACK_EXPLICIT" -eq 0 ]; then
        FALLBACK_BASE_URL=""
      fi
      shift 2
      ;;
    --base-url)
      [ $# -ge 2 ] || { echo "[error] Option $1 requires a value" >&2; usage >&2; exit 1; }
      BASE_URL="${2%/}"
      BASE_URL_EXPLICIT=1
      if [ "$FALLBACK_EXPLICIT" -eq 0 ]; then
        FALLBACK_BASE_URL=""
      fi
      shift 2
      ;;
    --local-dir)
      [ $# -ge 2 ] || { echo "[error] Option $1 requires a value" >&2; usage >&2; exit 1; }
      LOCAL_DIR="$2"
      shift 2
      ;;
    --wheelhouse)
      [ $# -ge 2 ] || { echo "[error] Option $1 requires a value" >&2; usage >&2; exit 1; }
      WHEELHOUSE="${2:?--wheelhouse expects a directory}"
      shift 2
      ;;
    --data-dir)
      [ $# -ge 2 ] || { echo "[error] Option $1 requires a value" >&2; usage >&2; exit 1; }
      DATA_DIR="$2"
      shift 2
      ;;
    --apps-dir)
      [ $# -ge 2 ] || { echo "[error] Option $1 requires a value" >&2; usage >&2; exit 1; }
      APPS_DIR="$2"
      APPS_DIR_CUSTOM=1
      shift 2
      ;;
    --bin-dir)
      [ $# -ge 2 ] || { echo "[error] Option $1 requires a value" >&2; usage >&2; exit 1; }
      BIN_DIR="$2"
      shift 2
      ;;
    --skip-clip)
      SKIP_CLIP=1
      shift
      ;;
    --skip-skill)
      SKIP_SKILL=1
      shift
      ;;
    --no-launch)
      NO_LAUNCH=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[error] Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

log() {
  printf '\033[1;36m[rawmemory]\033[0m %s\n' "$*" >&2
}

ok() {
  printf '\033[1;32m[ok]\033[0m %s\n' "$*" >&2
}

warn() {
  printf '\033[1;33m[warn]\033[0m %s\n' "$*" >&2
}

fail() {
  printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2
  exit 1
}

validate_base_url() {
  local label="$1"
  local url="$2"
  case "$url" in
    ""|*$'\n'*|*$'\r'*|*$'\t'*|*" "*|*"@"*|*"\\"*|*"/../"*|*"/..")
      fail "Invalid ${label}: must be a clean https:// URL without whitespace, userinfo, or traversal"
      ;;
  esac
  if [[ "$url" =~ ^https://([A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?)(:[0-9]+)?(/.*)?$ ]]; then
    local host="${BASH_REMATCH[1]}"
    case "$host" in
      *..*) fail "Invalid ${label}: malformed hostname" ;;
    esac
    return 0
  fi
  if [[ "$url" =~ ^http://(127\.0\.0\.1|localhost)(:[0-9]+)?(/.*)?$ ]]; then
    return 0
  fi
  fail "Invalid ${label}: must use https:// (or loopback http://127.0.0.1 / http://localhost)"
}

if ! [[ "$RELEASE_REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || [[ "$RELEASE_REPO" == *".."* ]]; then
  fail "Invalid release repository"
fi
if ! [[ "$RELEASE_TAG" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]] || [[ "$RELEASE_TAG" == *".."* ]]; then
  fail "Invalid release tag"
fi
validate_base_url "base URL" "$BASE_URL"
if [ -n "${FALLBACK_BASE_URL:-}" ]; then
  validate_base_url "fallback base URL" "$FALLBACK_BASE_URL"
fi
# Derive release filenames from final --tag first, then let --local-dir MANIFEST.json override MV3_FILE
# regardless of CLI flag ordering (--local-dir before or after --tag).
derive_release_filenames "$RELEASE_TAG"
if [ -n "$LOCAL_DIR" ]; then
  derive_mv3_from_local_manifest "$LOCAL_DIR"
fi
if ! [[ "$MV3_FILE" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*\.zip$ ]]; then
  fail "Invalid extension filename"
fi
if [ -n "$WHEELHOUSE" ]; then
  [ -n "$LOCAL_DIR" ] && [ -d "$LOCAL_DIR" ] && [ -d "$WHEELHOUSE" ] || fail "Offline installation requires both --local-dir and --wheelhouse directories"
  export UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never
fi

UV_MANAGED_DIR="$DATA_DIR/runtime/.rawmemory-uv-$UV_BOOTSTRAP_VERSION"
OS="$(uname -s)"
ARCH="$(uname -m)"
if [ "$OS" != "Darwin" ] && [ "$DRY_RUN" -eq 0 ]; then
  fail "This installer targets macOS (detected: $OS). For Linux/WSL, install the Python wheel via: uv pip install ${WHEEL_FILE}"
fi

# Fallback to ~/Applications if /Applications is not writable and caller didn't override
if [ "$DRY_RUN" -eq 0 ] && [ "$APPS_DIR_CUSTOM" -eq 0 ] && [ ! -w "$APPS_DIR" ]; then
  warn "/Applications is not writable without sudo; installing apps into $HOME/Applications instead."
  APPS_DIR="$HOME/Applications"
fi

REGISTER_SERVICES=0
if [ "$NO_LAUNCH" -eq 0 ] && [ "$APPS_DIR_CUSTOM" -eq 0 ] && [ "${DATA_DIR%/}" = "$HOME/.local/share/context-hub-v2" ]; then
  REGISTER_SERVICES=1
fi

if [ "$DRY_RUN" -eq 1 ]; then
  cat <<EOF
Raw Memory Beta Install Plan (${RELEASE_TAG})
  Mode:        $([ -n "$LOCAL_DIR" ] && printf 'local (%s)' "$LOCAL_DIR" || printf 'online (%s)' "$BASE_URL")
  System:      ${OS} ${ARCH}
  Data Dir:    ${DATA_DIR}
  Runtime:     ${DATA_DIR}/runtime (isolated Python 3.12 venv via uv)
  Bootstrap:   Prefer installed uv, otherwise verify private uv ${UV_BOOTSTRAP_VERSION} (offline requires existing uv)
  Apps Dir:    ${APPS_DIR}
  CLI Bin Dir: ${BIN_DIR}
  Components:
    - Raw Memory Python Core + Workbench + MCP + Vault (${WHEEL_FILE})
    - Read for Agent MV3 Extension (${MV3_FILE}) -> ${DATA_DIR}/extensions/browser/dist
EOF
  if [ "$ARCH" = "arm64" ]; then
    echo "    - Raw Memory.app (${DMG_FILE}) -> ${APPS_DIR}/Raw Memory.app"
    echo "    - Clip for Agent.app ($([ "$SKIP_CLIP" -eq 1 ] && echo "SKIP" || echo "${CLIP_FILE}"))"
  else
    echo "    - SKIP Raw Memory.app (${DMG_FILE}) and Clip for Agent.app (Apple silicon only)"
    echo "    - Workbench and collector LaunchAgents: $([ "$REGISTER_SERVICES" -eq 1 ] && echo "register" || echo "SKIP")"
  fi
  cat <<EOF
    - Record for Agent Local Skill ($([ "$SKIP_SKILL" -eq 1 ] && echo "SKIP" || echo "${SKILL_FILE}"))
    - Scrubbed Diagnostics Tool (${DIAG_FILE}) -> ${BIN_DIR}/rawmemory-diagnostics
EOF
  exit 0
fi

# A standalone installation may own the default port without a CLI runtime.
if [ "$NO_LAUNCH" -eq 0 ] && [ ! -e "$DATA_DIR/runtime" ] && { [ "$ARCH" = arm64 ] || [ "$REGISTER_SERVICES" -eq 1 ]; }; then
  if curl -q --noproxy '*' -fsS --max-time 1 -o /dev/null "http://127.0.0.1:8765/api/v2/health" 2>/dev/null; then
    fail "Another service is already running on port 8765. If you use Raw Memory Standalone, open its Workbench. Quit the active engine before switching installations."
  fi
fi

WORK_DIR="$(mktemp -d /tmp/rawmemory-install.XXXXXX)"
MOUNT_DIR=""

# Every replacement is staged on its destination volume. Keep the previous
# installation until all required components pass, including the CLI smoke test.
SLOT_COUNT=0
COMMITTED=0
INSTALL_LOCK=""
SLOT=""
declare -a SLOTS TARGETS

prepare_slot() {
  local dest="$1" parent
  parent="$(dirname "$dest")"
  mkdir -p "$parent"
  SLOT="$(mktemp -d "$parent/.rawmemory-stage.XXXXXX")"
  SLOTS[SLOT_COUNT]="$SLOT"
  TARGETS[SLOT_COUNT]="$dest"
  SLOT_COUNT=$((SLOT_COUNT + 1))
}

activate_slot() {
  local dest="$1" staged="${2:-$SLOT/next}"
  if [ "$staged" != create-runtime ] && [ ! -e "$staged" ] && [ ! -L "$staged" ]; then
    fail "No staged replacement for $dest"
  fi
  if [ -e "$dest" ] || [ -L "$dest" ]; then
    mv "$dest" "$SLOT/previous" || return 1
  else
    touch "$SLOT/was-absent" || return 1
  fi
  if [ "$staged" != create-runtime ]; then
    mv "$staged" "$dest" || return 1
  fi
}

cleanup() {
  local rc=$? i slot dest
  trap - EXIT INT TERM HUP
  set +e
  for ((i = SLOT_COUNT - 1; i >= 0; i--)); do
    slot="${SLOTS[$i]}"
    dest="${TARGETS[$i]}"
    if [ "$COMMITTED" -eq 0 ]; then
      if [ -e "$slot/previous" ] || [ -L "$slot/previous" ] || [ -f "$slot/was-absent" ]; then
        if [ -e "$dest" ] || [ -L "$dest" ]; then
          mv "$dest" "$slot/failed" || { warn "Recover previous installation from $slot"; continue; }
        fi
        if [ ! -f "$slot/was-absent" ]; then
          mv "$slot/previous" "$dest" || { warn "Recover previous installation from $slot"; continue; }
        fi
      fi
    fi
    rm -rf "$slot"
  done
  if [ -n "$MOUNT_DIR" ] && [ -d "$MOUNT_DIR" ]; then
    hdiutil detach "$MOUNT_DIR" -quiet 2>/dev/null || hdiutil detach "$MOUNT_DIR" -force -quiet 2>/dev/null || true
  fi
  if [ -n "$INSTALL_LOCK" ]; then
    rm -f "$INSTALL_LOCK/pid" "$INSTALL_LOCK/.pid.$$"
    rmdir "$INSTALL_LOCK" || warn "Inspect install lock: $INSTALL_LOCK"
  fi
  rm -rf "$WORK_DIR"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

verify_digest() {
  local file_path="$1" expected="$2" actual
  if ! [[ "$expected" =~ ^[0-9a-f]{64}$ ]]; then
    fail "Invalid SHA-256 for $(basename "$file_path")"
  fi
  actual="$(shasum -a 256 < "$file_path")" || fail "Cannot hash $(basename "$file_path")"
  actual="${actual%% *}"
  if [ "$expected" != "$actual" ]; then
    fail "SHA-256 mismatch for $(basename "$file_path")! expected=${expected} actual=${actual}"
  fi
  ok "Verified SHA-256: $(basename "$file_path") (${actual:0:12}...)"
}

verify_sha256() {
  local expected
  expected="$(awk '{print $1; exit}' "$2")" || fail "Cannot read SHA-256 sidecar"
  verify_digest "$1" "$expected"
}

find_uv() {
  local cand
  for cand in "$(type -P uv || true)" "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" "/opt/homebrew/bin/uv" "/usr/local/bin/uv"; do
    if [ -f "$cand" ] && [ -x "$cand" ] && ! [ "$cand" -ef "$UV_MANAGED_DIR/uv" ]; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  return 1
}

ensure_uv() {
  local archive="$WORK_DIR/uv.whl" wheel_path wheel_sha
  if UV_BIN="$(find_uv)"; then
    return 0
  fi
  case "$ARCH" in
    arm64)
      wheel_path="4f/b6/53273f03693939d28b735d44d37dadd578187efefab8f91e1b3fdfb5dbfe/uv-${UV_BOOTSTRAP_VERSION}-py3-none-macosx_11_0_arm64.whl"
      wheel_sha="facb765f1064d5831935155ff350e181a691aeb57671edac3df03e4fc19c43ee"
      UV_EXEC_SHA="3442c0f9e86bdf9bbbe8f8d4cabf52162716644c322886ef75235bc216882f6a"
      ;;
    x86_64)
      wheel_path="cc/44/25800c67dc2bfc113b878c51d46efb9de2db785315106197530caa393fdf/uv-${UV_BOOTSTRAP_VERSION}-py3-none-macosx_10_12_x86_64.whl"
      wheel_sha="278b26679b8213678e50c675d44fe374086ae4451c10503021fba1745af1317f"
      UV_EXEC_SHA="f4a05091babd76679eadf6c83b51aab487f28af7a9f8e2e54fa4cb0ba1f6b51a"
      ;;
    *) fail "No verified uv bootstrap for architecture: $ARCH" ;;
  esac
  UV_MANAGED=1
  UV_BIN="$WORK_DIR/uv"
  if [ -L "$UV_MANAGED_DIR" ] || [ -L "$UV_MANAGED_DIR/uv" ]; then
    fail "Refusing a symlinked private uv"
  elif [ -e "$UV_MANAGED_DIR" ]; then
    [ -f "$UV_MANAGED_DIR/uv" ] || fail "Invalid private uv installation"
    cp "$UV_MANAGED_DIR/uv" "$UV_BIN"
  else
    if [ -n "$WHEELHOUSE" ] || [ "${UV_OFFLINE:-0}" = 1 ] || [ "${UV_OFFLINE:-}" = true ]; then
      fail "Offline installation requires an existing uv executable"
    fi
    log "Downloading private uv $UV_BOOTSTRAP_VERSION ($ARCH) from PyPI..."
    curl -q --proto '=https' --proto-redir '=https' --tlsv1.2 --http1.1 -fsSL --retry 1 \
      --connect-timeout 15 --speed-limit 4096 --speed-time 15 \
      --max-time 90 --retry-max-time 105 --max-filesize 25000000 \
      -o "$archive" "https://files.pythonhosted.org/packages/$wheel_path" \
      || fail "Cannot download verified uv. Install uv from a trusted source or retry."
    verify_digest "$archive" "$wheel_sha"
    unzip -p "$archive" "uv-${UV_BOOTSTRAP_VERSION}.data/scripts/uv" > "$UV_BIN" \
      || fail "Cannot extract verified uv"
  fi
  verify_digest "$UV_BIN" "$UV_EXEC_SHA"
  chmod 700 "$UV_BIN"
}

curl_fetch_asset() {
  local url="$1"
  local dst="$2"
  if [[ "$url" == https://* ]]; then
    curl -q --proto '=https' --proto-redir '=https' --tlsv1.2 --http1.1 -fL --retry 3 --retry-delay 2 --retry-all-errors --connect-timeout 15 --speed-time 15 --speed-limit 4096 --max-time 120 -o "$dst" "$url"
  else
    curl -q --noproxy '*' --proto '=http,https' --proto-redir '=https' --tlsv1.2 --http1.1 -fL --retry 3 --retry-delay 2 --retry-all-errors --connect-timeout 15 --speed-time 15 --speed-limit 4096 --max-time 120 -o "$dst" "$url"
  fi
}

curl_fetch_sha256() {
  local url="$1"
  local dst="$2"
  if [[ "$url" == https://* ]]; then
    curl -q --proto '=https' --proto-redir '=https' --tlsv1.2 --http1.1 -fsL --retry 3 --retry-delay 2 --connect-timeout 10 --max-time 20 -o "$dst" "$url" 2>/dev/null
  else
    curl -q --noproxy '*' --proto '=http,https' --proto-redir '=https' --tlsv1.2 --http1.1 -fsL --retry 3 --retry-delay 2 --connect-timeout 10 --max-time 20 -o "$dst" "$url" 2>/dev/null
  fi
}

USE_MANAGED_PYTHON=0
create_venv() {
  if [ "$USE_MANAGED_PYTHON" -eq 1 ]; then
    # Without this flag uv itself may probe the macOS developer-tools stub.
    "$UV_BIN" venv --managed-python --python 3.12 "$1"
  else
    "$UV_BIN" venv --python 3.12 "$1"
  fi
}

# Check every archive before extraction, even without Xcode Command Line Tools.
# Do not probe /usr/bin/python3 by running it: on a stock Mac it is a GUI stub.
prepare_archive_python() {
  ARCHIVE_PY="$(type -P python3.12 || true)"
  if [ -z "$ARCHIVE_PY" ]; then
    if [[ "$OSTYPE" == darwin* ]] || command -v xcode-select >/dev/null 2>&1; then
      if ! xcode-select -p >/dev/null 2>&1; then USE_MANAGED_PYTHON=1; fi
    fi
    if [ "$USE_MANAGED_PYTHON" -eq 0 ]; then
      ARCHIVE_PY="$(type -P python3 || true)"
    fi
  fi
  if [ -z "$ARCHIVE_PY" ]; then
    # uv can reuse this interpreter for the real runtime. In offline mode,
    # missing Python must fail before replacing any installed component.
    create_venv "$WORK_DIR/verify"
    ARCHIVE_PY="$WORK_DIR/verify/bin/python"
  fi
}

inspect_zip_archive() {
  local zip_path="$1"
  "$ARCHIVE_PY" -I - "$zip_path" <<'PY'
import posixpath
import stat
import sys
import zipfile

MAX_MEMBERS = 4096
MAX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024

zip_path = sys.argv[1]
try:
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_MEMBERS:
            sys.exit(1)
        total_size = 0
        for info in infos:
            name = info.filename
            if not name or "\\" in name or name.startswith("/"):
                sys.exit(1)
            parts = name.split("/")
            if any(part == ".." for part in parts):
                sys.exit(1)
            norm = posixpath.normpath(name)
            if norm == ".." or norm.startswith("../") or norm.startswith("/"):
                sys.exit(1)
            file_type = stat.S_IFMT(info.external_attr >> 16)
            if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                sys.exit(1)
            total_size += max(0, int(info.file_size))
            if total_size > MAX_UNCOMPRESSED_BYTES:
                sys.exit(1)
except Exception:
    sys.exit(1)
PY
}

safe_unzip() {
  local zip_path="$1"
  local dest_dir="$2"
  inspect_zip_archive "$zip_path" || return 1
  unzip -q -o "$zip_path" -d "$dest_dir" || return 1
  if [ -n "$(find "$dest_dir" -type l -print 2>/dev/null)" ]; then
    return 1
  fi
  return 0
}

pid_is_alive() {
  local pid="$1"
  if kill -0 "$pid" 2>/dev/null; then
    return 0
  fi
  if ps -p "$pid" >/dev/null 2>&1; then
    return 0
  fi
  return 1
}

acquire_install_lock() {
  local lock_dir="$DATA_DIR/.rawmemory-install.lock"
  local recover_dir="$DATA_DIR/.rawmemory-install.lock.recover"
  if ! mkdir "$lock_dir" 2>/dev/null; then
    if [ -d "$lock_dir" ] && [ ! -L "$lock_dir" ] && mkdir "$recover_dir" 2>/dev/null; then
      local lock_pid=""
      if [ -f "$lock_dir/pid" ] && [ ! -L "$lock_dir/pid" ]; then
        lock_pid="$(tr -d '[:space:]' < "$lock_dir/pid" 2>/dev/null || true)"
      fi
      if [ -z "$lock_pid" ]; then
        sleep 0.2
        if [ -f "$lock_dir/pid" ] && [ ! -L "$lock_dir/pid" ]; then
          lock_pid="$(tr -d '[:space:]' < "$lock_dir/pid" 2>/dev/null || true)"
        fi
      fi
      if [[ "$lock_pid" =~ ^[1-9][0-9]*$ ]] && ! pid_is_alive "$lock_pid"; then
        warn "Recovering stale install lock left by dead PID ${lock_pid}: ${lock_dir}"
        rm -f "$lock_dir/pid"
        rmdir "$lock_dir" 2>/dev/null || true
      fi
      rmdir "$recover_dir" 2>/dev/null || true
    fi
    if ! mkdir "$lock_dir" 2>/dev/null; then
      fail "Cannot lock $lock_dir. Check the installer PID and previous run before retrying."
    fi
  fi
  INSTALL_LOCK="$lock_dir"
  printf '%s\n' "$$" > "$INSTALL_LOCK/.pid.$$"
  mv "$INSTALL_LOCK/.pid.$$" "$INSTALL_LOCK/pid"
}

fetch_asset() {
  local filename="$1"
  local required="${2:-1}"
  local dst="$WORK_DIR/$filename"
  local sha_dst="$WORK_DIR/${filename}.sha256"

  if [ -n "$LOCAL_DIR" ]; then
    if [ -f "$LOCAL_DIR/$filename" ]; then
      cp "$LOCAL_DIR/$filename" "$dst"
      if [ -f "$LOCAL_DIR/${filename}.sha256" ]; then
        cp "$LOCAL_DIR/${filename}.sha256" "$sha_dst"
        verify_sha256 "$dst" "$sha_dst"
      else
        warn "Local asset has no SHA-256 sidecar: $filename"
      fi
      printf '%s\n' "$dst"
      return 0
    fi
    if [ "$required" -eq 1 ]; then
      fail "Required local asset missing: $LOCAL_DIR/$filename"
    fi
    return 1
  fi

  log "Downloading ${filename}..."
  local asset_source_url="$BASE_URL"
  if ! curl_fetch_asset "${BASE_URL}/${filename}" "$dst"; then
    if [ -n "${FALLBACK_BASE_URL:-}" ] && [ "$FALLBACK_BASE_URL" != "$BASE_URL" ]; then
      warn "Primary download failed for ${filename}; retrying via rawmemory.app edge mirror..."
      asset_source_url="$FALLBACK_BASE_URL"
      if ! curl_fetch_asset "${FALLBACK_BASE_URL}/${filename}" "$dst"; then
        if [ "$required" -eq 1 ]; then
          fail "Failed to download required asset: ${filename}"
        fi
        return 1
      fi
    else
      if [ "$required" -eq 1 ]; then
        fail "Failed to download required asset: ${BASE_URL}/${filename}"
      fi
      return 1
    fi
  fi
  if curl_fetch_sha256 "${asset_source_url}/${filename}.sha256" "$sha_dst"; then
    verify_sha256 "$dst" "$sha_dst"
  else
    fail "No SHA-256 for downloaded asset: $filename"
  fi
  printf '%s\n' "$dst"
}

echo ""
echo "============================================================"
echo "  Raw Memory · Core Beta Installer (${RELEASE_TAG})"
echo "  Local-first Personal Raw Data & Memory Engine"
echo "============================================================"
echo ""

# Lock and check the target before inspecting any managed executable.
mkdir -p "$DATA_DIR" "$BIN_DIR" "$APPS_DIR"
chmod 700 "$DATA_DIR" 2>/dev/null || true

acquire_install_lock

# Operator-selected roots may be on external volumes. Never follow unexpected
# links *inside* managed subdirectories to a different installation or project.
for component in runtime extensions extensions/browser; do
  [ ! -L "$DATA_DIR/$component" ] || fail "Refusing to modify symlinked $component"
done
if [ "$SKIP_SKILL" -eq 0 ] && [ -L "$DATA_DIR/skills" ]; then
  fail "Refusing to modify symlinked skills"
fi

RUNTIME_DIR="$DATA_DIR/runtime"
RUNTIME_PY="$RUNTIME_DIR/bin/python"

ensure_uv
UV_VERSION="$("$UV_BIN" --version)" || fail "Cannot run uv"
[[ "$UV_VERSION" =~ ^uv[[:space:]][0-9]+\.[0-9]+\.[0-9]+ ]] || fail "Unexpected uv version"
ok "Using uv: $UV_BIN ($UV_VERSION)"

# Preflight the complete required download before touching any previous runtime.
WHEEL_PATH="$(fetch_asset "$WHEEL_FILE" 1)"
if [ "$MV3_FILE" != "$LEGACY_MV3_FILE" ]; then
  if ! MV3_ZIP="$(fetch_asset "$MV3_FILE" 0)"; then
    MV3_ZIP="$(fetch_asset "$LEGACY_MV3_FILE" 1)"
  fi
else
  MV3_ZIP="$(fetch_asset "$MV3_FILE" 1)"
fi
prepare_archive_python
EXT_DST="$DATA_DIR/extensions/browser/dist"
prepare_slot "$EXT_DST"
EXT_SLOT="$SLOT"
mkdir -p "$EXT_SLOT/next"
safe_unzip "$MV3_ZIP" "$EXT_SLOT/next" || fail "Refused unsafe or invalid MV3 archive"
[ -f "$EXT_SLOT/next/manifest.json" ] && [ ! -L "$EXT_SLOT/next/manifest.json" ] || fail "Missing MV3 manifest"
if [ "$ARCH" = "arm64" ]; then
  DMG_PATH="$(fetch_asset "$DMG_FILE" 1)"
  MOUNT_DIR="$WORK_DIR/mnt-rawmemory"
  mkdir -p "$MOUNT_DIR"
  hdiutil attach "$DMG_PATH" -nobrowse -readonly -mountpoint "$MOUNT_DIR" >/dev/null
  [ -d "$MOUNT_DIR/Raw Memory.app" ] && [ ! -L "$MOUNT_DIR/Raw Memory.app" ] || fail "Raw Memory.app not found inside DMG"
  prepare_slot "$APPS_DIR/Raw Memory.app"
  APP_SLOT="$SLOT"
  ditto --noextattr --norsrc "$MOUNT_DIR/Raw Memory.app" "$APP_SLOT/Raw Memory.app"
  codesign --verify --deep --strict "$APP_SLOT/Raw Memory.app"
  hdiutil detach "$MOUNT_DIR" -quiet
  MOUNT_DIR=""
fi

# Install at the final path so console-script shebangs never refer to a
# temporary directory. Preserve locally installed extras in the copied venv.
[ ! -L "$RUNTIME_DIR" ] || fail "Refusing to replace a symlinked runtime"
prepare_slot "$RUNTIME_DIR"
if [ -d "$RUNTIME_DIR" ]; then
  [ -x "$RUNTIME_PY" ] || fail "Existing runtime is not a usable Python environment"
  cp -cR "$RUNTIME_DIR" "$SLOT/next" 2>/dev/null || {
    rm -rf "$SLOT/next"
    cp -R "$RUNTIME_DIR" "$SLOT/next"
  }
  activate_slot "$RUNTIME_DIR"
elif [ -e "$RUNTIME_DIR" ]; then
  fail "Runtime path is not a directory"
else
  activate_slot "$RUNTIME_DIR" create-runtime
fi
if [ ! -x "$RUNTIME_PY" ]; then
  log "Creating isolated Python 3.12 runtime at ${RUNTIME_DIR}..."
  create_venv "$RUNTIME_DIR"
fi

# Keep the verified bootstrap private and inside the runtime rollback slot.
# Never expose it on PATH or replace a user-managed uv installation.
if [ "$UV_MANAGED" -eq 1 ]; then
  if [ ! -e "$UV_MANAGED_DIR" ]; then
    mkdir -m 700 "$UV_MANAGED_DIR"
    cp "$UV_BIN" "$UV_MANAGED_DIR/uv"
  fi
  verify_digest "$UV_MANAGED_DIR/uv" "$UV_EXEC_SHA"
fi

log "Installing Raw Memory engine wheel into isolated runtime..."
# Keep the managed runtime independent of cache files and filesystem clone support.
export UV_LINK_MODE="${UV_LINK_MODE:-copy}"
PIP_INDEX_ARGS=""
if [ -z "${UV_DEFAULT_INDEX:-}" ] && [ -z "${UV_INDEX_URL:-}" ] && [ -z "${UV_OFFLINE:-}" ]; then
  # Fast mirror detection for users on direct China networks (auto-falls back to official PyPI on any error)
  PYPI_MS="$(LC_ALL=C curl -q --proto '=https' --proto-redir '=https' --tlsv1.2 -fsSI -o /dev/null -w '%{time_total}' --max-time 3 https://pypi.org/simple/pip/ 2>/dev/null)" || PYPI_MS="9.0"
  ALIYUN_MS="$(LC_ALL=C curl -q --proto '=https' --proto-redir '=https' --tlsv1.2 -fsSI -o /dev/null -w '%{time_total}' --max-time 2 https://mirrors.aliyun.com/pypi/simple/pip/ 2>/dev/null)" || ALIYUN_MS="9.0"
  [ -n "$PYPI_MS" ] || PYPI_MS="9.0"
  [ -n "$ALIYUN_MS" ] || ALIYUN_MS="9.0"
  if LC_ALL=C awk -v a="$ALIYUN_MS" -v p="$PYPI_MS" 'BEGIN{exit !(((a + 0) * 1.5) < (p + 0) && (p + 0) > 0.35 && (a + 0) < 2.0)}' 2>/dev/null; then
    log "Detected faster regional PyPI mirror (Aliyun); accelerating dependency install..."
    PIP_INDEX_ARGS="--default-index https://mirrors.aliyun.com/pypi/simple"
  else
    TUNA_MS="$(LC_ALL=C curl -q --proto '=https' --proto-redir '=https' --tlsv1.2 -fsSI -o /dev/null -w '%{time_total}' --max-time 2 https://pypi.tuna.tsinghua.edu.cn/simple/pip/ 2>/dev/null)" || TUNA_MS="9.0"
    [ -n "$TUNA_MS" ] || TUNA_MS="9.0"
    if LC_ALL=C awk -v t="$TUNA_MS" -v p="$PYPI_MS" 'BEGIN{exit !((t + 0) < (p + 0) && (p + 0) > 0.5 && (t + 0) < 2.5)}' 2>/dev/null; then
      log "Detected faster regional PyPI mirror (Tsinghua); accelerating dependency install..."
      PIP_INDEX_ARGS="--default-index https://pypi.tuna.tsinghua.edu.cn/simple"
    fi
  fi
fi
if [ -n "$WHEELHOUSE" ]; then
  # Explicit, trusted offline wheelhouses may contain a different release.
  "$UV_BIN" pip install --offline --no-index --find-links "$WHEELHOUSE" --only-binary :all: \
    --python "$RUNTIME_PY" --reinstall-package context-instrumentality "$WHEEL_PATH"
else
  # Generated from uv.lock by scripts/sync_installer_requirements.py.
  # Pin transitives as well as direct dependencies on every index, including retry.
  cat > "$WORK_DIR/runtime.txt" <<'RAW_MEMORY_WHEELS'
annotated-doc==0.0.7 --hash=sha256:6bc31bbbec6dfaaedc1676dbc11dbda96fe22a2b5c400e9ebad113fec44a9dc6
annotated-types==0.8.0 --hash=sha256:f072f4d804ea359e4eaf198b1af7a8b0943881a87f31bb764f8bf219bb9419e0
anyio==4.16.0 --hash=sha256:c66ae634e0b8228396b801741beb3294326d4b6102f7bba4041c0dfb58c29026
attrs==26.1.0 --hash=sha256:c647aa4a12dfbad9333ca4e71fe62ddc36f4e63b2d260a37a8b83d2f043ac309
backports-zstd==1.9.0 --hash=sha256:8b1de28c01cd0fb0e51bd818409c8ff55aadff618780b35c461fd81be215280d --hash=sha256:9b81b4ad566c338eaea844edeacd9b93d89383ea2bc184ad4bbf7362a04a08e3
certifi==2026.11.20 --hash=sha256:7422df25243767b9877031a2248cb14d09ddac9beee846f4cef3d5c9191d488f
cffi==2.1.1 --hash=sha256:c8c69575568085ba0b1b10c0249d779a214aea6f6522e949a0fc9fb0fcb449d0 --hash=sha256:f81b3b8f3d4e343550fa4baa0e479bba9f2d29ce9c2e9b51d1ce1718d7442fcf
click==8.5.1 --hash=sha256:8bb5376d2006950386f8c6427613334a2acadc5f559cb80e638d00b4df957e37
cryptography==46.0.7 --hash=sha256:462ad5cb1c148a22b2e3bcc5ad52504dff325d17daf5df8d88c17dda1f75f2a4 --hash=sha256:ea42cbe97209df307fdc3b155f1b6fa2577c0defa8f1f7d3be7d31d189108ad4
fastapi==0.165.0 --hash=sha256:896f48462042bb4f162147eb8fac7e858753dc1f486765709baf105d70e4fc5b
h11==0.16.0 --hash=sha256:63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86
httpcore==1.0.9 --hash=sha256:2d400746a40668fc9dec9810239072b40b4484b640a8c38fd654a024c7a1bf55
httpx-sse==0.4.3 --hash=sha256:0ac1c9fe3c0afad2e0ebb25a934a59f4c7823b60792691f779fad2c5568830fc
httpx==0.28.1 --hash=sha256:d909fcccc110f8c7faf814ca82a9a4d816bc5a6dbfea25d6591d6985b8ba59ad
idna==3.20 --hash=sha256:ab7ae7122974553370f0bdb919e1a960b2cd1bc1ef0276416d896db81c14582c
jsonschema-specifications==2025.9.1 --hash=sha256:98802fee3a11ee76ecaca44429fda8a41bff98b00a0f2838151b113f210cc6fe
jsonschema==4.26.0 --hash=sha256:d489f15263b8d200f8387e64b4c3a75f06629559fb73deb8fdfb525f2dab50ce
mcp==1.30.0 --hash=sha256:666edb5009503e1047c9d60346a756f94b261f05cc2625f23d41c728ffc484d0
opentelemetry-api==1.45.2 --hash=sha256:2cbd737377e710ee740d261c94e93fa0f08e6d037c18f17513cc0a2d94479a34
packaging==26.3 --hash=sha256:d7193f7c8e4e93f444fde0262bf90af30e16fa0ad0ad44cb553c87339b23cd1c
pycparser==3.12 --hash=sha256:a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e
pydantic-core==2.50.5 --hash=sha256:24d23de96195ff9637e5940a7fbde3bea6a355b26fb5f491737dd803aa5d5a93 --hash=sha256:a9bcf23628860d5a90cacdc188ee3b7d0547a38eb985214f03e7002a6ca0e558
pydantic-settings==2.16.3 --hash=sha256:d1db16a2d34006323a1b42c0640898da58adfbad7ec30baaa9e2b18aafc08999
pydantic==2.14.4 --hash=sha256:653a2ad9f6d8858529c77c72717d0ea991d6c6837fe683246b2f4b2bbfc3fadc
pyjwt==2.15.1 --hash=sha256:42d59d631f7768a1028a64c7ff581a9bf7519804daf91fc5b6c56e30eec5e193
python-dotenv==1.2.4 --hash=sha256:42269a8a5b3fd54ffa6f3d84b18abed50064717576b4ecf03dc4a55d8aa04fdc
python-multipart==0.0.34 --hash=sha256:ebacd224bd686eee2f9aa1066a657affe07435a185834e05e5235e2e59173e91
pyyaml==6.0.4 --hash=sha256:1088ad740f50c13178dad16fbc2fa1f634c791d42c7009fdb390e38e5b90b788 --hash=sha256:4d30c2f186612bd2f9f07c08a4c96721af59cfc8da3ec7cb27dfa2834e8bb019
referencing==0.37.0 --hash=sha256:381329a9f99628c9069361716891d34ad94af76e461dcb0335825aecc7692231
rpds-py==2026.9.1 --hash=sha256:50906f5aea24b5a865cbd0a589698288631d9f3a54c3a937c83aefa95a0d14af --hash=sha256:e21c1429e205828ea886a2293a4a2c8e01f4c25d9893ca330e97a6cf73f52e7b
sse-starlette==3.7.1 --hash=sha256:c1bb3af0508c6c24cd4ab6257047654bbec01456a424bed36b36e8020cd7a37f
starlette==1.10.0 --hash=sha256:478c0ab3b4ced6e82719849c118fa406f0278a3499c1a898cd15cd31bdc38ce4
typing-extensions==4.16.0 --hash=sha256:481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8
typing-inspection==0.4.5 --hash=sha256:bc210535442b39e1bf2805e0c7a17dfd6a4ace760c84c7f7d16245d23a6b1c39
uvicorn==0.54.0 --hash=sha256:505bdb0f318731d45f1f712071fc781a8981f6847a31c902c9f5e652d4f67faf
RAW_MEMORY_WHEELS
  # fetch_asset verified the downloaded core wheel against its release sidecar.
  core_sha="$(shasum -a 256 < "$WHEEL_PATH")"
  printf '%s --hash=sha256:%s\n' "$WHEEL_PATH" "${core_sha%% *}" >> "$WORK_DIR/runtime.txt"
  pip_args=(--python "$RUNTIME_PY" --reinstall-package context-instrumentality
            --only-binary :all: --require-hashes -r "$WORK_DIR/runtime.txt")
  if [ -n "$PIP_INDEX_ARGS" ]; then
    # shellcheck disable=SC2086
    "$UV_BIN" pip install $PIP_INDEX_ARGS "${pip_args[@]}" \
      || "$UV_BIN" pip install "${pip_args[@]}"
  else
    "$UV_BIN" pip install "${pip_args[@]}"
  fi
fi
ok "Installed context-instrumentality into ${RUNTIME_DIR}"

# Verify before publishing links or quitting an already-running application.
for cli in raw-memory raw-memory-eval raw-collectors raw-vault; do
  "$RUNTIME_DIR/bin/$cli" --help >/dev/null
done
ok "Verified all four isolated CLI binaries"
for cli in raw-memory raw-memory-eval raw-collectors raw-vault; do
  [ ! -d "$BIN_DIR/$cli" ] || fail "CLI destination is a directory: $BIN_DIR/$cli"
  prepare_slot "$BIN_DIR/$cli"
  ln -s "$RUNTIME_DIR/bin/$cli" "$SLOT/next"
  activate_slot "$BIN_DIR/$cli"
done
ok "Linked CLIs into ${BIN_DIR} (raw-memory, raw-memory-eval, raw-collectors, raw-vault)"

# 3. Activate the already verified extension and desktop bundle.
SLOT="$EXT_SLOT"
activate_slot "$EXT_DST"
ok "Staged Read for Agent MV3 extension at ${EXT_DST}"
if [ "$ARCH" = "arm64" ]; then
  if [ "$APPS_DIR_CUSTOM" -eq 0 ]; then
    osascript -e 'quit app "Raw Memory"' 2>/dev/null || true
    sleep 1
    killall RawMemoryApp 2>/dev/null || true
  fi
  SLOT="$APP_SLOT"
  activate_slot "$APPS_DIR/Raw Memory.app" "$APP_SLOT/Raw Memory.app"
  codesign --verify --deep --strict "$APPS_DIR/Raw Memory.app"
  ok "Installed & verified: $APPS_DIR/Raw Memory.app"
else
  log "Skipping Raw Memory.app and Clip for Agent.app (Apple silicon only)."
fi

# 5. Install Clip for Agent.app (optional companion, enabled by default)
if [ "$SKIP_CLIP" -eq 0 ] && [ "$ARCH" = "arm64" ]; then
  CLIP_APP_DST="$APPS_DIR/Clip for Agent.app"
  CLIP_UP_TO_DATE=0
  if [ -d "$CLIP_APP_DST" ] && [ -f "$CLIP_APP_DST/Contents/Info.plist" ]; then
    CUR_CLIP_VER="$(/usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" "$CLIP_APP_DST/Contents/Info.plist" 2>/dev/null || true)"
    CUR_CLIP_BLD="$(/usr/libexec/PlistBuddy -c "Print :CFBundleVersion" "$CLIP_APP_DST/Contents/Info.plist" 2>/dev/null || true)"
    if [ "$CUR_CLIP_VER" = "$CLIP_EXPECTED_VERSION" ] && [ "$CUR_CLIP_BLD" = "$CLIP_EXPECTED_BUILD" ] && codesign --verify --deep --strict "$CLIP_APP_DST" 2>/dev/null; then
      CLIP_UP_TO_DATE=1
      ok "Clip for Agent.app already up to date (v${CUR_CLIP_VER} build ${CUR_CLIP_BLD}); skipping re-download"
    fi
  fi
  if [ "$CLIP_UP_TO_DATE" -eq 0 ]; then
    if CLIP_ZIP="$(fetch_asset "$CLIP_FILE" 0)"; then
      prepare_slot "$CLIP_APP_DST"
      CLIP_STAGE="$SLOT/extracted"
      mkdir -p "$CLIP_STAGE"
      if safe_unzip "$CLIP_ZIP" "$CLIP_STAGE" \
        && [ -d "$CLIP_STAGE/Clip for Agent.app" ] && [ ! -L "$CLIP_STAGE/Clip for Agent.app" ] \
        && ditto --noextattr --norsrc "$CLIP_STAGE/Clip for Agent.app" "$SLOT/Clip for Agent.app" \
        && codesign --verify --deep --strict "$SLOT/Clip for Agent.app"; then
        if [ "$APPS_DIR_CUSTOM" -eq 0 ]; then
          osascript -e 'quit app "Clip for Agent"' 2>/dev/null || true
          sleep 0.8
          killall ClipContext 2>/dev/null || true
          killall "Clip for Agent" 2>/dev/null || true
        fi
        activate_slot "$CLIP_APP_DST" "$SLOT/Clip for Agent.app"
        ok "Installed & verified: $CLIP_APP_DST"
      else
        warn "Optional Clip bundle failed validation. Previous installation retained."
      fi
    else
      warn "Optional asset ${CLIP_FILE} unavailable; skipping Clip for Agent."
    fi
  fi
fi

# Detect local edits, scripts, extra files and links before updating a skill.
# Sort the hashes, including relative paths, independent of find order.
skill_digest() (
  export LC_ALL=C
  cd "$1" || return 1
  find . -mindepth 1 ! -type d ! -path './.rawmemory-package.sha256' -print0 |
    while IFS= read -r -d '' entry; do
      [ -f "$entry" ] && [ ! -L "$entry" ] || exit 1
      shasum -a 256 "$entry" || exit 1
    done | sort | shasum -a 256 | awk '{print $1}'
)

skill_is_managed() {
  local dir="$1" expected actual
  [ ! -L "$dir" ] || return 1
  [ -e "$dir" ] || return 0
  [ -d "$dir" ] && [ ! -L "$dir/.rawmemory-package.sha256" ] || return 1
  if [ -f "$dir/.rawmemory-package.sha256" ]; then
    expected="$(cat "$dir/.rawmemory-package.sha256")" || return 1
  else
    # The unmodified v0.2.1-beta.1 shipped with the v0.5.0-beta.7 installer.
    expected=573e79ce9f0ecbd984292ba4518897a8554b4b22327ebfdf75aae3d3bbe45715
  fi
  actual="$(skill_digest "$dir")" || return 1
  [ "$actual" = "$expected" ]
}

# 6. Stage Record for Agent local audio skill
if [ "$SKIP_SKILL" -eq 0 ]; then
  if SKILL_ZIP="$(fetch_asset "$SKILL_FILE" 0)"; then
    SKILL_BASE="$DATA_DIR/skills"
    prepare_slot "$SKILL_BASE/record-for-agent"
    SKILL_STAGE="$SLOT/extracted/record-for-agent"
    if safe_unzip "$SKILL_ZIP" "$SLOT/extracted" \
      && [ -f "$SKILL_STAGE/SKILL.md" ] && [ ! -L "$SKILL_STAGE" ] && [ ! -L "$SKILL_STAGE/SKILL.md" ]; then
      if ! skill_is_managed "$SKILL_BASE/record-for-agent"; then
        warn "Local or modified Record for Agent skill retained at $SKILL_BASE/record-for-agent"
      elif [ -L "$SKILL_STAGE/.rawmemory-package.sha256" ] || ! SKILL_HASH="$(skill_digest "$SKILL_STAGE")"; then
        warn "Unexpected skill files. Previous installation retained."
      else
        printf '%s\n' "$SKILL_HASH" > "$SKILL_STAGE/.rawmemory-package.sha256"
        activate_slot "$SKILL_BASE/record-for-agent" "$SKILL_STAGE"
        ok "Staged Record for Agent skill at ${SKILL_BASE}/record-for-agent"
      fi
    else
      warn "Invalid optional skill archive. Previous installation retained."
    fi
  else
    warn "Optional asset ${SKILL_FILE} unavailable; skipping Record for Agent skill."
  fi
fi

# 7. Install scrubbed diagnostics helper
if ! DIAG_PATH="$(fetch_asset "$DIAG_FILE" 0)"; then
  DIAG_PATH=""
  if [ -n "$LOCAL_DIR" ] && [ -f "$(dirname "$LOCAL_DIR")/diagnostics.sh" ]; then
    DIAG_PATH="$(dirname "$LOCAL_DIR")/diagnostics.sh"
  fi
fi
if [ -n "$DIAG_PATH" ]; then
  [ ! -d "$BIN_DIR/rawmemory-diagnostics" ] || fail "Diagnostics path is a directory"
  prepare_slot "$BIN_DIR/rawmemory-diagnostics"
  cp "$DIAG_PATH" "$SLOT/next"
  chmod 755 "$SLOT/next"
  activate_slot "$BIN_DIR/rawmemory-diagnostics"
  ok "Installed diagnostics exporter: ${BIN_DIR}/rawmemory-diagnostics"
fi

COMMITTED=1

# 8b. Install nightly AutoDream LaunchAgent on live default macOS installs (non-fatal)
if [ "$REGISTER_SERVICES" -eq 1 ]; then
  if "$RUNTIME_PY" -c "import sys; from pathlib import Path; from context_collectors.service import sync_dream_launchagent; sync_dream_launchagent(data_dir=Path(sys.argv[1]), load=True)" "$DATA_DIR" >/dev/null 2>&1; then
    ok "Configured nightly AutoDream schedule (app.rawmemory.dream.plist)"
  fi
fi

workbench_ready() {
  # A 200 from another local service or a different library is not proof.
  curl -q --noproxy '*' -fsS --max-time 1 --max-filesize 65536 \
    "http://127.0.0.1:8765/api/v2/health" 2>/dev/null | \
    "$ARCHIVE_PY" -I -c '
import json, os, sys
try:
    h = json.loads(sys.stdin.buffer.read(65537))
    valid = (
        h.get("status") == "ok" and h.get("service") == "raw-memory-workbench"
        and h.get("engine_host_mode") == sys.argv[1]
        and os.path.samefile(h.get("data_dir", ""), sys.argv[2])
        and h.get("version") == sys.argv[3].split("-")[1]
    )
except Exception:
    valid = False
sys.exit(0 if valid else 1)
' "$1" "$DATA_DIR" "$WHEEL_FILE"
}

# 9. Launch Raw Memory.app (Apple Silicon) or install persistent LaunchAgents (Intel Mac), wait up to 20s for :8765
WORKBENCH_LIVE=0
APP_LAUNCHED=0
LAUNCHAGENT_LIVE=0
if [ "$NO_LAUNCH" -eq 0 ] && [ "$ARCH" = "arm64" ] && [ -d "$APPS_DIR/Raw Memory.app" ]; then
  log "Launching Raw Memory.app (first-time cold start may take 5-15s)..."
  # LaunchServices does not reliably inherit the invoking shell environment.
  launch_data_dir="$(cd "$DATA_DIR" && pwd -P)"
  if open -a "$APPS_DIR/Raw Memory.app" --env "CONTEXT_HUB_DATA_DIR=$launch_data_dir" --args --open-workbench 2>/dev/null; then
    APP_LAUNCHED=1
  fi
  sleep 1
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31 32 33 34 35 36 37 38 39 40; do
    if workbench_ready app-owned; then
      WORKBENCH_LIVE=1
      break
    fi
    sleep 0.5
  done
  if [ "$WORKBENCH_LIVE" -eq 1 ]; then
    ok "Raw Memory Workbench is LIVE at http://127.0.0.1:8765/"
    if [ "$APP_LAUNCHED" -eq 0 ]; then
      open "http://127.0.0.1:8765/#agents" 2>/dev/null || true
    fi
  else
    warn "Could not verify the installed Workbench at :8765. Check for another running engine, then use the Raw Memory menu bar icon to open Workbench."
  fi
elif [ "$ARCH" != "arm64" ] && [ "$REGISTER_SERVICES" -eq 1 ]; then
  log "Installing & starting persistent macOS background services (app.rawmemory.workbench + app.rawmemory.collectors)..."
  if "$RUNTIME_DIR/bin/raw-collectors" --data-dir "$DATA_DIR" service install --port 8765 >/dev/null 2>&1; then
    sleep 1
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31 32 33 34 35 36 37 38 39 40; do
      if workbench_ready standalone; then
        WORKBENCH_LIVE=1
        LAUNCHAGENT_LIVE=1
        break
      fi
      sleep 0.5
    done
    if [ "$WORKBENCH_LIVE" -eq 1 ]; then
      ok "Persistent macOS background services are LIVE at http://127.0.0.1:8765/ (auto-starts on login)"
      open "http://127.0.0.1:8765/#agents" 2>/dev/null || true
    else
      warn "Background LaunchAgents installed. Could not verify the installed Workbench at :8765. Check ${DATA_DIR}/logs/workbench.err.log if needed."
    fi
  else
    warn "Could not auto-register macOS LaunchAgents. Run: ${BIN_DIR}/raw-collectors service install --port 8765"
  fi
fi

echo ""
echo "============================================================"
echo "  ✅ Raw Memory 安装完成！ (${RELEASE_TAG})"
echo "============================================================"
echo ""
if [ "$NO_LAUNCH" -eq 1 ]; then
  echo "  已按要求跳过启动和后台任务注册。"
  echo "  在终端检查命令行工具：\"$RUNTIME_DIR/bin/raw-memory\" --version"
elif [ "$WORKBENCH_LIVE" -eq 1 ] && [ "$APP_LAUNCHED" -eq 1 ]; then
  echo "  在 Raw Memory 窗口中打开工作台，或访问 http://127.0.0.1:8765/ 。"
elif [ "$WORKBENCH_LIVE" -eq 1 ] && [ "$LAUNCHAGENT_LIVE" -eq 1 ]; then
  echo "  后台服务已启动。请在浏览器访问 http://127.0.0.1:8765/ 。"
else
  echo "  工作台启动后，请在浏览器访问 http://127.0.0.1:8765/ 。"
fi
echo ""
echo "  选择采集来源，在工作台「接入 Agent」里手动连接本机助手，即可按需检索新记录。"
echo "  可暂停采集、排除网站或会话，已保存的记录可单独撤回。"
echo "  安装不会自动接入助手。远程访问需单独授权。"
echo "  Choose your sources. In Workbench → Connect Agents, manually connect a local assistant to search new records."
echo "  Pause capture, exclude sites or chats, or withdraw saved records. Remote access needs separate authorization."
if [ "$ARCH" = "arm64" ]; then
echo "  💡 以后随时可从 Mac 右上角菜单栏的 Raw Memory 图标打开工作台。"
echo "     建议在首次引导或菜单栏中开启「登录时自动启动」，重启电脑后自动后台守护，无需终端命令。"
elif [ "$WORKBENCH_LIVE" -eq 1 ] && [ "$LAUNCHAGENT_LIVE" -eq 1 ]; then
echo "  💡 已配置 macOS 后台常驻服务（LaunchAgent），关闭终端与重启电脑后均会自动保持运行。"
else
printf '  💡 如需后台常驻与开机自启，请执行：%q --data-dir %q service install --port 8765\n' "${BIN_DIR}/raw-collectors" "$DATA_DIR"
fi
echo ""
echo "  ── 以下均为可选增强，用顺手后再按需开启（现在完全不用管）──"
echo "  · 浏览器阅读插件目录：${EXT_DST}"
if [ "$SKIP_CLIP" -eq 0 ] && [ -d "$APPS_DIR/Clip for Agent.app" ]; then
echo "  · 剪贴板伴侣：已安装 Clip for Agent（快捷键 ⌘⇧C）"
fi
echo "  · 更多连接器 / 完整文档 / 问题反馈：https://rawmemory.app/beta"
if [ -x "$BIN_DIR/rawmemory-diagnostics" ]; then
echo "  · 隐私脱敏诊断导出：${BIN_DIR}/rawmemory-diagnostics"
fi
echo "============================================================"
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    ZSHRC_HAS_BIN=0
    # Literal shell variable or tilde in the user's startup file.
    # shellcheck disable=SC2016
    if [ -f "$HOME/.zshrc" ] && grep -qsF "$BIN_DIR" "$HOME/.zshrc"; then
      ZSHRC_HAS_BIN=1
    elif [ -f "$HOME/.zshrc" ] && [ "$BIN_DIR" = "$HOME/.local/bin" ] && grep -qsE '(\$HOME|~)/\.local/bin' "$HOME/.zshrc"; then
      ZSHRC_HAS_BIN=1
    fi
    if [ "$ZSHRC_HAS_BIN" -eq 0 ]; then
      echo ""
      echo "提示：如需在终端直接运行 raw-memory 命令，可将以下一行加入 ~/.zshrc："
      echo "  export PATH=\"${BIN_DIR}:\$PATH\""
    fi
    ;;
esac
