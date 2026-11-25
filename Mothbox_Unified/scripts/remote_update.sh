#!/bin/bash
# remote_update.sh -- Safe OTA firmware update for remote Mothbox nodes.
#
# Performs:
#   1. Git repository & clean working tree verification
#   2. `git fetch` and fast-forward-only check (`git merge --ff-only`)
#   3. Syntax & undefined-name validation (`py_compile` + `check_names.py`)
#   4. Automatic rollback (`git reset --hard <prev_sha>`) if any validation fails
#
# Usage:
#   bash /home/pi/Desktop/Mothbox/scripts/remote_update.sh [--repo DIR] [--branch BRANCH] [--remote REMOTE] [--dry-run]

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_DIR="$DEFAULT_REPO"
REMOTE="origin"
TARGET_BRANCH=""
DRY_RUN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --repo)
      REPO_DIR="${2:?--repo requires a path}"
      shift 2
      ;;
    --branch)
      TARGET_BRANCH="${2:?--branch requires a name}"
      shift 2
      ;;
    --remote)
      REMOTE="${2:?--remote requires a name}"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --help|-h)
      echo "Usage: $(basename "$0") [--repo DIR] [--branch BRANCH] [--remote REMOTE] [--dry-run]"
      exit 0
      ;;
    *)
      echo "[remote_update] ERROR: Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

echo "----------------- STARTING REMOTE_UPDATE -----------------"
echo "Current time: $(date '+%Y-%m-%d %H:%M:%S')"
echo "Repository  : $REPO_DIR"

if ! git -C "$REPO_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "[remote_update] ERROR: $REPO_DIR is not a git work tree." >&2
  echo "[remote_update] Boxes deployed via rsync (flash_mothbox.py) exclude .git." >&2
  echo "[remote_update] Re-flash via flash_mothbox.py or initialize a git clone first." >&2
  exit 1
fi

GIT_ROOT=$(git -C "$REPO_DIR" rev-parse --show-toplevel)
if [ -d "$GIT_ROOT/Mothbox_Unified" ]; then
  FW_DIR="$GIT_ROOT/Mothbox_Unified"
else
  FW_DIR="$GIT_ROOT"
fi

# Check for uncommitted tracked modifications before touching HEAD
# (ignore fileMode-only differences so prior chmod +x never blocks OTA updates)
if ! git -C "$GIT_ROOT" -c core.fileMode=false diff --quiet || ! git -C "$GIT_ROOT" -c core.fileMode=false diff --cached --quiet; then
  echo "[remote_update] ERROR: Working tree has uncommitted tracked changes; aborting safely." >&2
  git -C "$GIT_ROOT" -c core.fileMode=false status --short >&2
  exit 1
fi

PREV_SHA=$(git -C "$GIT_ROOT" rev-parse HEAD)
CUR_BRANCH=$(git -C "$GIT_ROOT" rev-parse --abbrev-ref HEAD)
if [ -z "$TARGET_BRANCH" ]; then
  TARGET_BRANCH="$CUR_BRANCH"
fi
echo "Previous SHA: $PREV_SHA (branch: $CUR_BRANCH)"

echo "[remote_update] Fetching from $REMOTE..."
if ! git -C "$GIT_ROOT" fetch --prune "$REMOTE"; then
  echo "[remote_update] ERROR: git fetch failed." >&2
  exit 1
fi

REMOTE_REF="$REMOTE/$TARGET_BRANCH"
if ! git -C "$GIT_ROOT" rev-parse --verify "$REMOTE_REF" >/dev/null 2>&1; then
  echo "[remote_update] ERROR: Remote ref '$REMOTE_REF' not found." >&2
  exit 1
fi

TARGET_SHA=$(git -C "$GIT_ROOT" rev-parse "$REMOTE_REF")
if [ "$PREV_SHA" = "$TARGET_SHA" ]; then
  echo "[remote_update] Already up to date at $PREV_SHA."
  exit 0
fi

if ! git -C "$GIT_ROOT" merge-base --is-ancestor "$PREV_SHA" "$TARGET_SHA"; then
  echo "[remote_update] ERROR: $REMOTE_REF ($TARGET_SHA) is NOT a fast-forward from $PREV_SHA." >&2
  echo "[remote_update] Refusing non-fast-forward update on unattended remote node." >&2
  exit 1
fi

echo "[remote_update] Fast-forward available: $PREV_SHA -> $TARGET_SHA"
if [ "$DRY_RUN" = "1" ]; then
  git -C "$GIT_ROOT" diff --stat "$PREV_SHA".."$TARGET_SHA"
  echo "[remote_update] DRY-RUN complete; no changes applied."
  exit 0
fi

rollback() {
  local reason="$1"
  echo "[remote_update] ROLLBACK: $reason" >&2
  echo "[remote_update] Reverting to previous SHA $PREV_SHA..." >&2
  git -C "$GIT_ROOT" reset --hard "$PREV_SHA"
  echo "[remote_update] Rollback complete. Current SHA: $(git -C "$GIT_ROOT" rev-parse HEAD)" >&2
}

if ! git -C "$GIT_ROOT" -c core.fileMode=false merge --ff-only "$REMOTE_REF"; then
  rollback "git merge --ff-only failed"
  exit 1
fi

# Collect Python files to syntax-check
PY_FILES=()
while IFS= read -r f; do
  PY_FILES+=("$f")
done < <(find "$FW_DIR" -maxdepth 2 -name "*.py" \
  ! -path "*/legacy*" ! -path "*/__pycache__/*" | sort)

if [ ${#PY_FILES[@]} -eq 0 ]; then
  rollback "No Python files found under $FW_DIR after merge"
  exit 1
fi

echo "[remote_update] Running python3 -m py_compile on ${#PY_FILES[@]} file(s)..."
if ! python3 -m py_compile "${PY_FILES[@]}"; then
  rollback "py_compile syntax validation failed"
  exit 1
fi

CHECK_NAMES="$FW_DIR/tests/check_names.py"
if [ -f "$CHECK_NAMES" ]; then
  echo "[remote_update] Running check_names.py undefined-name check..."
  if ! python3 "$CHECK_NAMES"; then
    rollback "check_names.py validation failed"
    exit 1
  fi
fi

# Ensure executable bits on shell scripts and primary Python entry points
# (do NOT blindly chmod +x library modules tracked as 100644, e.g. mothbox_paths.py / readThrottled.py)
shopt -s nullglob
SH_SCRIPTS=("$FW_DIR"/scripts/*.sh)
shopt -u nullglob
if [ ${#SH_SCRIPTS[@]} -gt 0 ]; then
  chmod +x "${SH_SCRIPTS[@]}" 2>/dev/null || true
fi
for entry in "$FW_DIR/Scheduler.py" "$FW_DIR/TakePhoto.py" "$FW_DIR/CloudSync.py"; do
  [ -f "$entry" ] && chmod +x "$entry" 2>/dev/null || true
done

NEW_SHA=$(git -C "$GIT_ROOT" rev-parse --short HEAD)
echo "[remote_update] SUCCESS: Updated $PREV_SHA -> $NEW_SHA ($TARGET_BRANCH)"
echo "--end remote_update----------------------------------"
exit 0
