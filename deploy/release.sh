#!/bin/sh
# Ship one commit to a Docker Compose install of Athena and record exactly what was shipped.
#
#   deploy/release.sh [--dry-run] <ssh-target> <git-ref>      e.g. deploy/release.sh deploy@athena.example.com main
#
# On the server, as root (the ssh user needs passwordless sudo, or log in as root and set ATHENA_SUDO=""):
#   1. back up both databases (this checkout's deploy/backup/athena-backup.sh)
#   2. unpack `git archive <commit>` into a fresh folder beside the running one, with the server-only files
#      (.env, agentwebui.env, athena.yaml) copied in and DEPLOYED_REV written as "<ref> @ <UTC time> (<full sha>)"
#   3. tag the running images :pre-<short sha>, then build the new ones (the running stack keeps serving meanwhile)
#   4. swap folders (the old one stays as app.prev-<short sha>), `docker compose up -d --build`
#   5. wait for /healthz to answer 200; if it doesn't, print the commands that roll back
# --dry-run prints every remote command instead of running it. Nothing here prints .env, agentwebui.env or athena.yaml.
# Settings: ATHENA_REMOTE_ROOT (default /opt/athena), ATHENA_HEALTH_URL (default http://127.0.0.1:8088/healthz),
# ATHENA_SUDO (default "sudo -n").
set -eu

usage() {
    echo "usage: deploy/release.sh [--dry-run] <ssh-target> <git-ref>" >&2
    exit 2
}
DRY=no
if [ "${1:-}" = --dry-run ]; then
    DRY=yes
    shift
fi
[ "$#" -eq 2 ] || usage
TARGET=$1
REF=$2
ROOT="${ATHENA_REMOTE_ROOT:-/opt/athena}"
HEALTH_URL="${ATHENA_HEALTH_URL:-http://127.0.0.1:8088/healthz}"
SUDO="${ATHENA_SUDO-sudo -n}"

# Everything below goes into commands run as root on the server, so only plain characters get through.
case "$TARGET" in ''|-*|*[!A-Za-z0-9._@:-]*) echo "release: '$TARGET' doesn't look like an ssh target (user@host)" >&2; exit 2 ;; esac
case "$REF" in ''|-*|*[!A-Za-z0-9._/~^@{}-]*) echo "release: '$REF' is not a plain git ref" >&2; exit 2 ;; esac
case "$ROOT" in /*) ;; *) echo "release: ATHENA_REMOTE_ROOT must be an absolute path" >&2; exit 2 ;; esac
case "$ROOT" in *[!A-Za-z0-9._/-]*) echo "release: ATHENA_REMOTE_ROOT has unusual characters" >&2; exit 2 ;; esac
case "$HEALTH_URL" in *[!A-Za-z0-9._/:-]*) echo "release: ATHENA_HEALTH_URL has unusual characters" >&2; exit 2 ;; esac
case "$SUDO" in ''|sudo|'sudo -n') ;; *) echo "release: ATHENA_SUDO must be empty, 'sudo' or 'sudo -n'" >&2; exit 2 ;; esac

cd "$(dirname "$0")/.."
cd "$(git rev-parse --show-toplevel)"
if [ -n "$(git status --porcelain)" ]; then
    echo "release: the work tree has uncommitted changes; commit or remove them first (what ships must be a commit)" >&2
    exit 1
fi
SHA=$(git rev-parse --verify --quiet "$REF^{commit}") || { echo "release: '$REF' is not a commit here" >&2; exit 1; }
SHORT=$(git rev-parse --short=10 "$SHA")
WHEN=$(date -u +%Y-%m-%dT%H:%M:%SZ)
REV_LINE="$REF @ $WHEN ($SHA)"
if [ -z "$(git branch -r --contains "$SHA" 2>/dev/null)" ]; then
    echo "release: WARNING: $SHORT is on no remote branch this checkout knows of. Push it, so production runs a commit"
    echo "         that exists somewhere other than this computer."
fi
NEW="$ROOT/app.new-$SHORT"
PREV="$ROOT/app.prev-$SHORT"
TARBALL="$ROOT/release-$SHORT.tar.gz"

step=0
say() {
    step=$((step + 1))
    echo "[$step] $*"
}
show() {  # show PROMPT: print stdin as commands, each after PROMPT
    while IFS= read -r line; do
        printf '    %s %s\n' "$1" "$line"
    done
}
remote() {  # remote DESCRIPTION, commands on stdin: run on the server as root with POSIX sh, stopping at the first failure
    say "$1"
    if [ "$DRY" = yes ]; then
        show "$TARGET#"
    else
        { echo 'set -eu'; cat; } | ssh "$TARGET" "$SUDO sh -s"
    fi
}

swapped=no
healthy=no
rollback() {
    status=$?
    if [ "$DRY" = yes ] || [ "$healthy" = yes ]; then
        return
    fi
    if [ "$swapped" = no ]; then
        echo "release: FAILED before the swap (exit $status); the running version is untouched." >&2
        return
    fi
    cat >&2 <<EOF
release: FAILED after the swap (exit $status): $REF ($SHORT) did not come up answering 200 on /healthz.
To roll back to the previous version, on $TARGET:
    cd $ROOT && sudo mv app app.failed-$SHORT && sudo mv app.prev-$SHORT app
    cd $ROOT/app && for img in \$(sudo docker compose config --images); do sudo docker image inspect "\${img%:*}:pre-$SHORT" >/dev/null 2>&1 && sudo docker image tag "\${img%:*}:pre-$SHORT" "\$img"; done
    sudo docker compose up -d && curl -s -o /dev/null -w '%{http_code}\\n' $HEALTH_URL
If the new version changed the database and the old one can't read it, restore the backup from step 1
(docs/DEPLOYMENT.md, Backups: Restore). Logs: cd $ROOT/app && sudo docker compose logs --tail 100 athena
EOF
}
trap rollback EXIT

if [ "$DRY" = yes ]; then
    echo "Dry run: releasing $REF ($SHA) to $TARGET would run these steps (nothing is sent):"
else
    echo "Releasing $REF ($SHA) to $TARGET"
fi

say "back up both databases before anything changes (this checkout's deploy/backup/athena-backup.sh)"
if [ "$DRY" = yes ]; then
    echo "{ echo \"ATHENA_APP_DIR='$ROOT/app'; export ATHENA_APP_DIR\"; cat deploy/backup/athena-backup.sh; } | ssh $TARGET \"$SUDO sh -s\"" | show '$'
else
    { echo "ATHENA_APP_DIR='$ROOT/app'; export ATHENA_APP_DIR"; cat deploy/backup/athena-backup.sh; } | ssh "$TARGET" "$SUDO sh -s"
fi

say "send the code of $SHORT to $TARBALL"
if [ "$DRY" = yes ]; then
    echo "git archive --format=tar.gz $SHA | ssh $TARGET \"$SUDO tee '$TARBALL' >/dev/null\"" | show '$'
else
    git archive --format=tar.gz "$SHA" | ssh "$TARGET" "$SUDO tee '$TARBALL' >/dev/null"
fi

remote "unpack into $NEW with the server-only files and DEPLOYED_REV" <<EOF
if [ -e '$PREV' ]; then echo "$PREV exists: $SHORT was released here before and that folder is its rollback point. Move it aside, then run again." >&2; exit 1; fi
rm -rf '$NEW'
mkdir -p '$NEW'
tar -xzf '$TARBALL' -C '$NEW'
rm -f '$TARBALL'
for f in .env agentwebui.env athena.yaml; do if [ -f '$ROOT/app/'"\$f" ]; then cp -p '$ROOT/app/'"\$f" '$NEW/'"\$f"; fi; done
for f in .env athena.yaml; do [ -f '$NEW/'"\$f" ] || { echo "\$f is missing from $ROOT/app, so it can't be carried over" >&2; exit 1; }; done
printf '%s\n' '$REV_LINE' > '$NEW/DEPLOYED_REV'
for f in \$(ls -A '$ROOT/app'); do [ -e '$NEW/'"\$f" ] || echo "not carried over (only in the running folder): \$f"; done
EOF

remote "tag the running images :pre-$SHORT (the rollback point)" <<EOF
cd '$ROOT/app'
for img in \$(docker compose config --images); do if docker image inspect "\$img" >/dev/null 2>&1; then docker image tag "\$img" "\${img%:*}:pre-$SHORT"; echo "\$img -> \${img%:*}:pre-$SHORT"; fi; done
EOF

remote "build the new images while the running version keeps serving" <<EOF
cd '$NEW'
proj=\$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' .env | tail -n 1 | tr -d "\"' ")
docker compose -p "\${proj:-app}" build
EOF

remote "swap folders: the running one becomes $PREV" <<EOF
cd '$ROOT'
mv app '$PREV'
mv '$NEW' app
EOF
swapped=yes

remote "start the new version" <<EOF
cd '$ROOT/app'
docker compose up -d --build
EOF

remote "wait for $HEALTH_URL to answer 200" <<EOF
code=none
i=0
while [ "\$i" -lt 60 ]; do code=\$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 '$HEALTH_URL' || true); if [ "\$code" = 200 ]; then break; fi; i=\$((i + 1)); sleep 2; done
echo "healthz: \$code"
[ "\$code" = 200 ]
cat '$ROOT/app/DEPLOYED_REV'
EOF
healthy=yes

if [ "$DRY" = yes ]; then
    echo "Dry run: nothing was sent to $TARGET."
else
    echo "Released $REF ($SHA) to $TARGET. Previous version kept in $PREV and images :pre-$SHORT."
fi
