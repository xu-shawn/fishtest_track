#!/usr/bin/env bash
# fishtest_track status report, run by cron on the VPS every 30 minutes:
#
#   MAILTO=""
#   15,45 * * * * $HOME/fishtest_track/update.sh
#
# Install a copy outside the clone (cp deploy/update.sh ~/fishtest_track/), so a
# run is never reading this file while the clone updates it.
#
# Works in a shallow clone of main (only the latest commit), so the clone stays
# a few megabytes however long the history grows. If main moves while a
# snapshot is being made, the snapshot is taken again on top of it, up to three
# times. A run that starts while the previous one is still going is skipped.
#
# Reads two tokens from $ENV_FILE (mode 600):
#   FISHTEST_API_TOKEN   a fishtest API token, read scope (from the /user page)
#   GITHUB_ACCESS_TOKEN  a GitHub token that can push to the repository
#
# Log: $BASE/update.log (the one before in update.log.1)
set -euo pipefail

REPO=xu-shawn/fishtest_track
BASE="${FISHTEST_TRACK_HOME:-$HOME/fishtest_track}"
CLONE="$BASE/repo"
ENV_FILE="${FISHTEST_TRACK_ENV:-$HOME/.config/fishtest_track/env}"
LOG="$BASE/update.log"
PY=/usr/bin/python3
ATTEMPTS=3

# Automatic commits are made by a bot identity rather than the repository
# owner's, so they stay out of anyone's contribution graph. Nobody can own an
# address at .invalid (RFC 2606), so GitHub never links them to an account.
export GIT_AUTHOR_NAME="fishtest_track bot" GIT_AUTHOR_EMAIL="bot@fishtest-track.invalid"
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
export GIT_TERMINAL_PROMPT=0

mkdir -p "$BASE"
if [ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -gt 1000000 ]; then
  mv -f "$LOG" "$LOG.1"
fi
exec >>"$LOG" 2>&1

log() { echo "$(date -u '+%Y-%m-%d %H:%M:%S') $*"; }
trap 'log "failed at line $LINENO (exit $?)"' ERR

exec 9>"$BASE/update.lock"
if ! flock -n 9; then
  log "the previous run is still going; skipping this one"
  exit 0
fi

# shellcheck source=/dev/null
. "$ENV_FILE"
: "${GITHUB_ACCESS_TOKEN:?missing from $ENV_FILE}"
export FISHTEST_API_TOKEN="${FISHTEST_API_TOKEN:-}"

# git gets the GitHub token from this helper, which reads it from the
# environment of that one git command, so the token is never written to
# .git/config, put in a remote URL or shown in a process list.
git_remote() {
  GIT_TOKEN="$GITHUB_ACCESS_TOKEN" git -c credential.helper= \
    -c 'credential.helper=!f() { test "$1" = get && printf "username=x-access-token\npassword=%s\n" "$GIT_TOKEN"; }; f' \
    "$@"
}

if [ ! -d "$CLONE/.git" ]; then
  git init -q -b main "$CLONE"
  git -C "$CLONE" remote add origin "https://github.com/$REPO.git"
fi
cd "$CLONE"
# Small and steady on a 1 GB machine: no reflogs keeping old snapshots alive,
# no automatic gc in the middle of a run (each run ends with one), one packing
# thread, and network operations that give up when the connection stalls.
git config core.logAllRefUpdates false
git config gc.auto 0
git config pack.threads 1
git config pack.windowMemory 64m
git config http.lowSpeedLimit 1000
git config http.lowSpeedTime 60
# Lock files left by a run that died (power cut, out of memory); the flock
# above means no other run is using the clone.
rm -f .git/index.lock .git/HEAD.lock .git/shallow.lock .git/packed-refs.lock \
  .git/refs/heads/main.lock

pushed=""
for attempt in $(seq "$ATTEMPTS"); do
  git_remote fetch -q --depth=1 origin main
  git checkout -q -f -B main FETCH_HEAD
  git clean -q -fd

  timeout 20m "$PY" -m monitor collect
  rm -rf build/charts
  timeout 10m "$PY" -m monitor charts --out build/charts

  # The charts go to the charts branch as a single parentless commit that
  # replaces the one before, so chart images never pile up in the history.
  export GIT_INDEX_FILE="$BASE/charts-index"
  rm -f "$GIT_INDEX_FILE"
  tree=$(cd build/charts && git --work-tree=. add -A . && git write-tree)
  unset GIT_INDEX_FILE
  charts=$(git commit-tree "$tree" -m "Charts $(date -u '+%Y-%m-%d %H:%M') UTC")
  git_remote push -q --force origin "$charts:refs/heads/charts"

  # Linking to the exact commit gives every update fresh image URLs, so
  # GitHub's image cache never shows stale charts.
  timeout 10m "$PY" -m monitor readme --charts-url "https://raw.githubusercontent.com/$REPO/$charts"
  git add data README.md
  if git diff --cached --quiet; then
    log "nothing changed"
    pushed=none
    break
  fi
  git commit -q -m "Status report $(date -u '+%Y-%m-%d %H:%M') UTC"
  if git_remote push -q origin HEAD:main; then
    log "pushed $(git rev-parse --short HEAD)"
    pushed=yes
    break
  fi
  log "main moved during attempt $attempt; taking the snapshot again"
  sleep 30
done

# Keep only what the clone needs now: earlier runs' commits and charts are
# unreachable once main has moved on, so this deletes them.
git gc -q --prune=now

if [ -z "$pushed" ]; then
  log "gave up after $ATTEMPTS attempts"
  exit 1
fi
