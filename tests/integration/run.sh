#!/usr/bin/env bash
# The plugin inside real Hermes installs: test_real_hermes.py once per Hermes, each in its own throwaway home.
#
# Usage: plugin/tests/integration/run.sh [--python PY [--hermes-src TREE]]... [--no-cli] [--keep] [--out DIR]
#
#   --python PY        a Hermes venv's interpreter (repeat for several Hermes releases)
#   --hermes-src TREE  that Hermes's source tree, put first on sys.path (default: the tree PY imports)
#   --no-cli           skip the Hermes CLI checks (plugins install/enable/list/validate, hervi status): faster,
#                      and no dependency environment gets built in the throwaway home
#   --keep             keep each run's folder (home, logs) instead of deleting it
#   --out DIR          where run folders and logs go (default plugin/tests/integration/.out, gitignored)
#
# With no --python: HERVI_HERMES_PYTHON, else the first ~/.hermes/installs venv (and HERVI_HERMES_SRC for its tree).
# Example, both supported releases:
#   plugin/tests/integration/run.sh \
#     --python ~/.hermes/installs/*/environments/*/venv/bin/python --hermes-src ~/.hermes/hermes-agent \
#     --python "$V023/venv/bin/python" --hermes-src "$V023_TREE"
#
# Every run gets an empty environment (env -i) with HOME, HERMES_HOME, HERMES_GATEWAY_LOCK_DIR, XDG_STATE_HOME and
# TMPDIR inside its own folder, so nothing reads or writes ~/.hermes or finds another Hermes on this machine. The
# CLI checks build Hermes's plugin dependency environment in that home (a few hundred MB), deleted afterwards.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PLUGIN="$(cd "$HERE/../.." && pwd)"
OUT="$HERE/.out"
CLI=1
KEEP=0
PYTHONS=()
TREES=()

while [ $# -gt 0 ]; do
  case "$1" in
    --python) PYTHONS+=("$2"); TREES+=(""); shift 2 ;;
    --hermes-src)
      [ ${#PYTHONS[@]} -gt 0 ] || { echo "--hermes-src follows its --python" >&2; exit 2; }
      TREES[${#TREES[@]}-1]="$2"; shift 2 ;;
    --no-cli) CLI=0; shift ;;
    --keep) KEEP=1; shift ;;
    --out) OUT="$2"; shift 2 ;;
    -h|--help) sed -n '2,21p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ ${#PYTHONS[@]} -eq 0 ]; then
  DEFAULT_PY="${HERVI_HERMES_PYTHON:-$(ls -d "$HOME"/.hermes/installs/*/environments/*/venv/bin/python 2>/dev/null | head -1)}"
  [ -n "$DEFAULT_PY" ] || { echo "No Hermes Python found: pass --python or set HERVI_HERMES_PYTHON" >&2; exit 2; }
  PYTHONS=("$DEFAULT_PY")
  TREES=("${HERVI_HERMES_SRC:-}")
fi

mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"
# System directories only (git is there): no gh or other credential helpers for the clone to try.
SEARCH_PATH="/usr/bin:/bin:/usr/sbin:/sbin"
FAILED=0
SUMMARY=()

for index in "${!PYTHONS[@]}"; do
  PY="${PYTHONS[$index]}"
  TREE="${TREES[$index]}"
  [ -x "$PY" ] || { echo "Not an interpreter: $PY" >&2; exit 2; }
  if [ -z "$TREE" ]; then
    TREE="$(env -i PATH="$SEARCH_PATH" "$PY" -I -c \
      'import os, tui_gateway; print(os.path.dirname(os.path.dirname(os.path.abspath(tui_gateway.__file__))))')"
  fi
  [ -f "$TREE/tui_gateway/server_requests.py" ] || { echo "Not a Hermes source tree: $TREE" >&2; exit 2; }
  TREE="$(cd "$TREE" && pwd)"
  WORK="$(mktemp -d "$OUT/run.XXXXXX")"
  mkdir -p "$WORK/home" "$WORK/locks" "$WORK/state" "$WORK/user" "$WORK/tmp"
  touch "$WORK/home/.hervi-integration-home"
  LOG="$WORK.log"
  echo "==> Hervi plugin in $TREE ($PY)"
  set +e
  # HERMES_DISABLE_LAZY_INSTALLS: a Hermes git checkout otherwise builds a dependency environment for the new
  # data root on the first import of hermes_bootstrap and re-executes this process in it.
  env -i PATH="$SEARCH_PATH" HOME="$WORK/user" TMPDIR="$WORK/tmp" LANG=en_US.UTF-8 HERMES_DISABLE_LAZY_INSTALLS=1 \
    HERMES_HOME="$WORK/home" HERMES_GATEWAY_LOCK_DIR="$WORK/locks" XDG_STATE_HOME="$WORK/state" \
    XDG_CONFIG_HOME="$WORK/user/.config" XDG_CACHE_HOME="$WORK/user/.cache" \
    HERVI_IT_HERMES_SRC="$TREE" HERVI_IT_PLUGIN="$PLUGIN" HERVI_IT_CLI="$CLI" \
    "$PY" -I "$HERE/test_real_hermes.py" -v > "$LOG" 2>&1
  STATUS=$?
  set -e
  grep -E '^\[hervi-it\]|^(Ran|OK|FAILED)' "$LOG" | sed 's/^/    /' || true
  if [ $STATUS -eq 0 ]; then
    SUMMARY+=("ok      $TREE")
  else
    FAILED=1
    SUMMARY+=("FAILED  $TREE (log: $LOG)")
    grep -E '^(FAIL|ERROR):' "$LOG" | sed 's/^/    /' || true
  fi
  if [ $KEEP -eq 0 ]; then
    rm -rf "$WORK"
    [ $STATUS -eq 0 ] && rm -f "$LOG"
  else
    echo "    kept $WORK"
  fi
done

echo
printf '%s\n' "${SUMMARY[@]}"
exit $FAILED
