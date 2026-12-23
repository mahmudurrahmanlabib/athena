#!/bin/sh
# Nightly backup of a Docker Compose install: consistent copies of Athena's database (with the console's override
# file) and the chat app's database, taken while both run, then copied out of their Docker volumes into a folder only
# root can read, rotated, and (with ATHENA_BACKUP_REMOTE) copied off the server with rclone.
#
# Run by athena-backup.timer, by deploy/release.sh before every release, or by hand: sudo athena-backup
# Settings (environment, or /etc/default/athena-backup):
#   ATHENA_APP_DIR        the compose project folder              (default /opt/athena/app)
#   ATHENA_BACKUP_DIR     where the copies are kept on the server (default /opt/athena/backups)
#   ATHENA_BACKUP_KEEP    copies of each kind kept there          (default 30)
#   ATHENA_BACKUP_REMOTE  an rclone destination, e.g. b2:my-bucket/athena (default: none, copies stay on this disk)
# .env is never copied: it holds ATHENA_SECRET_KEY and the other secrets, which belong in a password manager.
set -eu

if [ -f /etc/default/athena-backup ]; then
    . /etc/default/athena-backup
fi
APP_DIR="${ATHENA_APP_DIR:-/opt/athena/app}"
DEST="${ATHENA_BACKUP_DIR:-/opt/athena/backups}"
KEEP="${ATHENA_BACKUP_KEEP:-30}"
REMOTE="${ATHENA_BACKUP_REMOTE:-}"

finished=no
report() {
    status=$?
    if [ "$finished" != yes ]; then
        echo "athena-backup: FAILED (exit $status), see above; earlier copies in $DEST are kept" >&2
    fi
}
trap report EXIT

case "$KEEP" in
    ''|*[!0-9]*|0) echo "athena-backup: ATHENA_BACKUP_KEEP must be a whole number above 0" >&2; exit 2 ;;
esac

umask 077
mkdir -p "$DEST"
chmod 700 "$DEST"
cd "$APP_DIR"

# Athena: copies inside its own volume first (--keep 14 there), checked before they count.
athena_out=$(docker compose exec -T athena athena backup --out /data/backups --keep 14 --verify)
# The chat app: its own backup command; it keeps no rotation, so its folder is trimmed to 14 here.
chats_out=$(docker compose exec -T agentwebui python -m agentwebui backup)
docker compose exec -T agentwebui sh -c 'ls -1t /data/backups/chats-*.db 2>/dev/null | tail -n +15 | while read -r f; do rm -f -- "$f"; done'

copied=0
copy_out() {  # copy_out SERVICE PATH-IN-CONTAINER
    case "$2" in
        /data/backups/*) ;;
        *) echo "athena-backup: unexpected backup path from $1: $2" >&2; return 1 ;;
    esac
    name=$(basename "$2")
    docker compose cp "$1:$2" "$DEST/$name.partial"
    chmod 600 "$DEST/$name.partial"
    mv -f "$DEST/$name.partial" "$DEST/$name"
    copied=$((copied + 1))
}

athena_db=$(printf '%s\n' "$athena_out" | sed -n 1p)
[ -n "$athena_db" ] || { echo "athena-backup: athena backup printed no file" >&2; exit 1; }
copy_out athena "$athena_db"
override=$(printf '%s\n' "$athena_out" | sed -n 2p)
if [ -n "$override" ]; then
    copy_out athena "$override"
fi
trusted=$(printf '%s\n' "$athena_out" | sed -n 3p)  # which secrets are an Admin's: belongs to that override
if [ -n "$trusted" ]; then
    copy_out athena "$trusted"
fi
chats_db=$(printf '%s\n' "$chats_out" | tail -n 1)
[ -n "$chats_db" ] || { echo "athena-backup: the chat app's backup printed no file" >&2; exit 1; }
copy_out agentwebui "$chats_db"

# Rotate only the names these commands write, so copies made by hand in the same folder are kept. The names hold
# letters, digits, dots and dashes only, so reading them from ls is safe.
prune() {  # prune GLOB (relative to $DEST, unquoted on purpose so it expands): keep the newest $KEEP
    ls -1t -- $1 2>/dev/null | tail -n +"$((KEEP + 1))" | while read -r f; do rm -f -- "$f"; done
}
cd "$DEST"
prune 'athena-[0-9]*T[0-9]*Z.db'
prune 'athena.override-[0-9]*T[0-9]*Z.yaml'
prune 'athena.override-[0-9]*T[0-9]*Z.trusted.json'
prune 'chats-[0-9]*-[0-9]*.db'

offsite="kept on this server only (set ATHENA_BACKUP_REMOTE to copy them off it)"
if [ -n "$REMOTE" ]; then
    rclone copy "$DEST" "$REMOTE"
    offsite="copied off the server with rclone"
fi

finished=yes
echo "athena-backup: $copied files ($(basename "$athena_db"), $(basename "$chats_db")) in $DEST, $offsite"
