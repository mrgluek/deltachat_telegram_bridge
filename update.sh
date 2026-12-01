#!/bin/bash
set -eE  # -E: the ERR trap below also fires inside main()
cd "$(dirname "$0")"

# Prevent git from hanging on interactive credentials prompt
export GIT_TERMINAL_PROMPT=0

# Deploys the newest release: the highest vX.Y.Z tag, not the tip of master, so
# only what was explicitly released reaches the server. In .env.local:
#   UPDATE_REF=v2.30.0   stay on that release (roll back; empty = newest again)
#   UPDATE_REF=master    follow a branch instead, as before releases
#   HEALTH_WAIT=60       seconds to wait after a deploy before checking that the container runs
#   VERIFY_TAGS=1        deploy only a release whose signature checks out (git verify-tag; a
#                        branch target is checked with git verify-commit). Without it anyone who
#                        can push a vX.Y.Z tag to GitHub or to the mirror gets code run here.
#   ALLOWED_SIGNERS=/path/allowed_signers   for SSH-signed tags (git config gpg.format ssh):
#                        the file listing the keys that may sign releases. GPG-signed tags are
#                        checked against the deploy user's own keyring.
# A tag that was moved on the remote makes the fetch fail ("would clobber
# existing tag"): released versions do not change, so check before deleting
# the local tag.

# The whole script is one function: bash reads a script while running it, and
# the git reset below rewrites this file.
main() {

# --- HEALTHCHECKS SUPPORT ---
# Create a .env.local file in this directory to enable monitoring:
#   echo 'MONITOR_URL=https://ping.gluek.info/ping/YOUR-UUID' > .env.local
[ -f .env.local ] && . .env.local

hc_ping() {
    [ -n "$MONITOR_URL" ] && curl -fsS -m 10 --retry 5 -o /dev/null "${MONITOR_URL}${1:-}" || true
}
fail() {
    echo "❌ ERROR: $*"
    hc_ping /fail
    exit 1
}
trap 'hc_ping /fail' ERR
hc_ping /start

# --- BACKUP REMOTE ---
BACKUP_REMOTE_URL="https://git.gluek.info/gluek/deltachat_telegram_bridge"

if ! git remote get-url backup &>/dev/null; then
    echo "➕ Adding Forgejo mirror as 'backup' remote..."
    git remote add backup "$BACKUP_REMOTE_URL"
fi

echo "Checking for updates..."

# --- FALLBACK LOGIC ---
ACTIVE_REMOTE=""

if git fetch --tags origin; then
    ACTIVE_REMOTE="origin"
    echo "✅ GitHub (origin) is reachable."
elif git fetch --tags backup; then
    ACTIVE_REMOTE="backup"
    echo "⚠️ GitHub unreachable. Using Forgejo (backup) instead."
else
    fail "Both GitHub and Forgejo are unreachable (or a release tag was moved, see above)!"
fi

# --- CONTAINER HEALTH ---
# State of the bridge container: "<id> <running> <restarting> <restart count>", or nothing.
# The last id and count are kept in HEALTH_STATE_FILE (untracked and git-ignored, in this directory,
# so `git reset --hard` leaves it alone) to see whether the restart count grew since the last run.
HEALTH_STATE_FILE="${HEALTH_STATE_FILE:-.update_health_state}"
container_state() {
    local cid
    cid=$(docker compose ps -q bridge 2>/dev/null | head -n 1)
    [ -n "$cid" ] && docker inspect -f '{{.Id}} {{.State.Running}} {{.State.Restarting}} {{.RestartCount}}' "$cid" 2>/dev/null
}
record_container_state() {
    local st
    st=$(container_state || true)
    [ -n "$st" ] && echo "${st%% *} ${st##* }" > "$HEALTH_STATE_FILE"
    return 0
}
check_container_health() {
    local st last last_id last_count
    st=$(container_state || true)
    last=$(cat "$HEALTH_STATE_FILE" 2>/dev/null || true)
    last_id=${last%% *}
    last_count=${last##* }
    # shellcheck disable=SC2086
    set -- $st
    record_container_state
    if [ -z "$st" ] || [ "$2" != "true" ] || [ "$3" != "false" ]; then
        docker compose logs --tail 30 bridge 2>&1 || true
        fail "The container is not running or is restarting (id/running/restarting/restarts: ${st:-not found}). Roll back with UPDATE_REF=<previous tag> in .env.local."
    fi
    if [ -n "$last" ] && [ "$1" = "$last_id" ] && [ "$4" -gt "${last_count:-0}" ]; then
        docker compose logs --tail 30 bridge 2>&1 || true
        fail "The container restarted ${last_count} -> $4 times since the last run ($1). Roll back with UPDATE_REF=<previous tag> in .env.local."
    fi
}

# --- WHAT TO DEPLOY ---
if [ -z "$UPDATE_REF" ]; then
    TAG=$(git tag -l 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1 || true)
    if [ -z "$TAG" ]; then
        fail "No release tag (vX.Y.Z) found."
    fi
    TARGET="refs/tags/$TAG"
    WHAT="release $TAG"
elif git rev-parse --verify --quiet "refs/tags/$UPDATE_REF^{commit}" >/dev/null; then
    TARGET="refs/tags/$UPDATE_REF"
    WHAT="release $UPDATE_REF (pinned by UPDATE_REF)"
elif git rev-parse --verify --quiet "refs/remotes/$ACTIVE_REMOTE/$UPDATE_REF" >/dev/null; then
    TARGET="refs/remotes/$ACTIVE_REMOTE/$UPDATE_REF"
    WHAT="branch $UPDATE_REF on $ACTIVE_REMOTE (UPDATE_REF)"
else
    fail "UPDATE_REF=$UPDATE_REF is neither a tag nor a branch on $ACTIVE_REMOTE."
fi

REMOTE=$(git rev-parse "$TARGET^{commit}")
LOCAL=$(git rev-parse HEAD)

FORCE=false
if [ "$1" = "-f" ] || [ "$1" = "--force" ]; then
    FORCE=true
fi

if [ "$LOCAL" != "$REMOTE" ] || [ "$FORCE" = true ]; then
    if [ "$FORCE" = true ]; then
        echo "🔄 Force update requested."
    else
        if [ "$VERIFY_TAGS" = "1" ]; then
            # The same check whichever remote the release came from
            case "$TARGET" in
                refs/tags/*) VERIFY_CMD=(verify-tag "$TARGET") ;;
                *) VERIFY_CMD=(verify-commit "$REMOTE") ;;
            esac
            if [ -n "$ALLOWED_SIGNERS" ]; then
                git -c "gpg.ssh.allowedSignersFile=$ALLOWED_SIGNERS" "${VERIFY_CMD[@]}" >/dev/null 2>&1 || fail "Signature check failed for $WHAT: not deploying."
            else
                git "${VERIFY_CMD[@]}" >/dev/null 2>&1 || fail "Signature check failed for $WHAT: not deploying."
            fi
            echo "🔏 Signature of $WHAT verified."
        fi
        echo "🆕 Deploying $WHAT..."
        git reset --hard "$REMOTE"
    fi
    docker compose up -d --build
    docker image prune -f
    # A container that exits at once (a bad image, a permission problem) is restarted in a loop by
    # `restart: unless-stopped`; `up -d` still succeeds. Take the state now as the baseline, wait,
    # then run the same check as every other run.
    record_container_state
    sleep "${HEALTH_WAIT:-60}"
    check_container_health "after the update"
    echo "✅ Updated, restarted, and cleaned up old images: $(git describe --tags --always). Container is running."
else
    # The same check on every run: without it the next cron run would report success for a
    # bridge that is still restarting in a loop.
    check_container_health "on this run"
    echo "✅ Already on $WHAT (via $ACTIVE_REMOTE), container is running. Use -f to force rebuild."
fi

hc_ping
}

main "$@"
exit
