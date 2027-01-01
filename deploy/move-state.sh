#!/usr/bin/env bash
# Moves Home Assistant's setup between machines.
#
#   ./move-state.sh export [archive]          pack this machine's setup into one file
#   ./move-state.sh import <archive> [--force] unpack it here and start the stack
#
# The setup is everything Home Assistant keeps in deploy/homeassistant/: your
# account, the Whisper, Piper and Ollama connections, the voice pipeline and
# the database. Git ignores all of it, so this is the way to carry it across.
#
# The archive contains your password hash and login tokens. Do not commit it
# or leave it anywhere shared.
#
# Not included: logs; configuration.yaml, which comes from git; and .env,
# which differs between machines.

set -euo pipefail
cd "$(dirname "$0")"

STATE_DIR=homeassistant

fail() { printf '\nmove-state: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-1}"
}

need_docker() {
  docker info >/dev/null 2>&1 || fail "Docker is not running. Start it and run this again."
}

# True once someone has created an account. A Home Assistant that has only
# been started, as setup.sh leaves it, has state files but nothing to lose.
has_account() {
  [ -f "$STATE_DIR/.storage/onboarding" ] \
    || grep -q '"is_owner": *true' "$STATE_DIR/.storage/auth" 2>/dev/null
}

ha_is_running() {
  [ -n "$(docker compose ps -q --status running homeassistant 2>/dev/null)" ]
}

do_export() {
  local archive=${1:-jarvis-ha-state-$(date +%Y%m%d-%H%M%S).tar.gz}
  [ -d "$STATE_DIR/.storage" ] || fail "Nothing to export: $STATE_DIR/.storage does not exist."
  [ ! -e "$archive" ] || fail "$archive already exists. Choose another name."
  need_docker

  # Home Assistant must be stopped so the database is written out in full.
  local was_running=no
  if ha_is_running; then
    was_running=yes
    echo "Stopping Home Assistant..."
    docker compose stop homeassistant
    trap 'echo "Starting Home Assistant again..."; docker compose start homeassistant' EXIT
  fi

  echo "Packing $STATE_DIR/ into $archive..."
  # COPYFILE_DISABLE stops macOS tar adding "._" files other systems trip over.
  COPYFILE_DISABLE=1 tar -czf "$archive" -C "$STATE_DIR" \
    --exclude './configuration.yaml' \
    --exclude './home-assistant.log*' \
    --exclude './.ha_run.lock' \
    .
  chmod 600 "$archive"

  echo
  echo "Wrote $archive ($(du -h "$archive" | cut -f1 | tr -d ' '))."
  echo "It contains your password hash and login tokens: keep it private."
  echo "On the other machine: SKIP_CONFIGURE=1 ./setup.sh, then ./move-state.sh import <archive>"
  [ "$was_running" = yes ] || echo "Home Assistant was not running and has been left stopped."
}

do_import() {
  local archive="" force=no arg
  for arg in "$@"; do
    case "$arg" in
      --force) force=yes ;;
      -*) fail "Unknown option: $arg" ;;
      *) [ -z "$archive" ] || fail "Give one archive."; archive=$arg ;;
    esac
  done
  [ -n "$archive" ] || usage
  [ -f "$archive" ] || fail "$archive does not exist."
  [ -f .env ] || fail "deploy/.env does not exist. Run ./setup.sh first."
  tar -tzf "$archive" | grep -q '^\./\.storage/' \
    || fail "$archive is not a Home Assistant state archive made by './move-state.sh export'."
  need_docker

  # A newer Home Assistant's state does not load in an older one.
  local from to
  from=$(tar -xzOf "$archive" ./.HA_VERSION 2>/dev/null | tr -d '\r\n' || true)
  to=$(grep -E '^HA_IMAGE=' .env | tail -n 1 | tr -d '\r' | sed 's/.*://')
  if [ -n "$from" ] && [ "$from" != "$to" ]; then
    echo "Warning: the archive is from Home Assistant $from and this machine runs $to."
    echo "Set HA_IMAGE in deploy/.env to the same version if it fails to start."
  fi

  if has_account && [ "$force" != yes ]; then
    fail "This machine already has a Home Assistant account and setup. To replace it, run: ./move-state.sh import $archive --force   (the current setup is saved first as a backup)"
  fi

  if ha_is_running; then
    echo "Stopping Home Assistant..."
    docker compose stop homeassistant
  fi

  if has_account; then
    local backup
    backup=jarvis-ha-state-replaced-$(date +%Y%m%d-%H%M%S).tar.gz
    echo "Backing up the current setup to $backup..."
    COPYFILE_DISABLE=1 tar -czf "$backup" -C "$STATE_DIR" --exclude './configuration.yaml' .
    chmod 600 "$backup"
  elif [ -d "$STATE_DIR/.storage" ]; then
    echo "This machine has a blank Home Assistant with no account; replacing it."
  fi
  if [ -d "$STATE_DIR" ]; then
    find "$STATE_DIR" -mindepth 1 -maxdepth 1 ! -name configuration.yaml -exec rm -rf {} +
  fi

  echo "Unpacking $archive into $STATE_DIR/..."
  mkdir -p "$STATE_DIR"
  tar -xzf "$archive" -C "$STATE_DIR"

  echo "Starting the stack..."
  docker compose up -d

  local port
  port=$(grep -E '^HA_PORT=' .env | tail -n 1 | cut -d= -f2- | tr -d '\r')
  echo
  echo "Imported. Home Assistant takes a minute to start: http://localhost:$port"
  echo "Log in with the account from the machine the archive came from."
}

case "${1:-}" in
  export) shift; do_export "$@" ;;
  import) shift; do_import "$@" ;;
  -h|--help) usage 0 ;;
  *) usage ;;
esac
