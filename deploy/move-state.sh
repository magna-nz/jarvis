#!/usr/bin/env bash
# Moves Home Assistant's setup between machines.
#
#   ./move-state.sh export [archive]           pack this machine's setup into one file
#   ./move-state.sh import <archive> [--force] unpack it here and start the stack
#
# The setup is everything Home Assistant keeps in deploy/homeassistant/: your
# account, the Whisper, Piper and Ollama connections, the voice pipeline and
# the database. Git ignores all of it, so this is the way to carry it across.
#
# The archive contains your password hash and login tokens. Do not commit it
# or leave it anywhere shared. Git ignores the default name,
# jarvis-ha-state-*.tar.gz; a name you choose yourself is yours to keep out.
#
# Not included: logs; configuration.yaml, which comes from git; and .env,
# which differs between machines.

set -euo pipefail

# Git Bash on Windows rewrites arguments that look like Unix paths before
# Docker sees them. These turn that off.
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'

# Archives hold secrets: create them readable by this user only.
umask 077

SCRIPT=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
cd "$(dirname "$0")"

STATE_DIR=homeassistant

fail() { printf '\nmove-state: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,6p' "$SCRIPT" | sed 's/^# \{0,1\}//'
  exit "${1:-1}"
}

need_docker() {
  docker info >/dev/null 2>&1 || fail "Docker is not running. Start it and run this again."
}

# True once someone has created an account. A Home Assistant that has only
# been started has state files but nothing to lose. When the account file
# exists but cannot be read (Home Assistant on Linux writes it as root), assume
# there is an account: the safe mistake is to ask for --force.
has_account() {
  [ -f "$STATE_DIR/.storage/onboarding" ] && return 0
  [ -e "$STATE_DIR/.storage/auth" ] || return 1
  [ -r "$STATE_DIR/.storage/auth" ] || return 0
  grep -q '"is_owner": *true' "$STATE_DIR/.storage/auth"
}

# Stops the script if Docker cannot say; guessing "stopped" would let a live
# database be packed or overwritten.
ha_is_running() {
  local running
  running=$(docker compose ps -q --status running homeassistant 2>&1) \
    || fail "Could not ask Docker whether Home Assistant is running: $running"
  [ -n "$running" ]
}

# Packs the state directory into $1. Home Assistant must be stopped.
pack() {
  local archive=$1
  [ ! -e "$archive" ] || fail "$archive already exists. Choose another name."
  # COPYFILE_DISABLE stops macOS tar adding "._" files other systems trip over.
  if ! COPYFILE_DISABLE=1 tar -czf "$archive" -C "$STATE_DIR" \
      --exclude './configuration.yaml' \
      --exclude './home-assistant.log*' \
      --exclude './.ha_run.lock' \
      .; then
    rm -f "$archive"
    fail "Could not pack $STATE_DIR/ into $archive. Nothing was changed."
  fi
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
  pack "$archive"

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
  [ -f .env ] || fail "deploy/.env does not exist. Run SKIP_CONFIGURE=1 ./setup.sh first."
  need_docker

  if has_account && [ "$force" != yes ]; then
    fail "This machine already has a Home Assistant account and setup. To replace it, run: ./move-state.sh import $archive --force   (the current setup is saved first as a backup)"
  fi

  # Unpack beside the real directory first. Nothing that exists is touched
  # until the archive has unpacked in full and looks like Home Assistant state.
  incoming=$(mktemp -d ./ha-incoming.XXXXXX)
  restart_on_exit=no
  trap 'rm -rf "$incoming"; if [ "$restart_on_exit" = yes ]; then echo "Starting Home Assistant again, unchanged..."; docker compose start homeassistant; fi' EXIT
  echo "Unpacking $archive to check it..."
  tar -xzf "$archive" -C "$incoming" \
    || fail "$archive could not be unpacked. Nothing was changed."
  if [ ! -d "$incoming/.storage" ] || [ ! -f "$incoming/.HA_VERSION" ]; then
    fail "$archive is not a Home Assistant state archive made by './move-state.sh export'. Nothing was changed."
  fi
  # configuration.yaml comes from git, never from an archive.
  rm -f "$incoming/configuration.yaml"

  # A newer Home Assistant's state does not load in an older one.
  local from to
  from=$(tr -d '\r\n' <"$incoming/.HA_VERSION")
  to=$(grep -E '^HA_IMAGE=' .env | tail -n 1 | tr -d '\r"' | sed 's/.*://')
  if [ -n "$from" ] && [ "$from" != "$to" ]; then
    echo "Warning: the archive is from Home Assistant $from and this machine runs $to."
    echo "Set HA_IMAGE in deploy/.env to the same version if it fails to start."
  fi

  if ha_is_running; then
    echo "Stopping Home Assistant..."
    docker compose stop homeassistant
    restart_on_exit=yes
  fi

  # Checked again now that Home Assistant has written everything out: an
  # account may have been created while this was running.
  if has_account; then
    [ "$force" = yes ] || fail "An account was created on this machine while the import was starting. Nothing was changed. Add --force to replace it."
    local backup
    backup=jarvis-ha-state-replaced-$(date +%Y%m%d-%H%M%S).tar.gz
    echo "Backing up the current setup to $backup..."
    pack "$backup"
  elif [ -d "$STATE_DIR/.storage" ]; then
    echo "This machine has a blank Home Assistant with no account; replacing it."
  fi

  echo "Replacing $STATE_DIR/ with the archive's contents..."
  restart_on_exit=no
  mkdir -p "$STATE_DIR"
  find "$STATE_DIR" -mindepth 1 -maxdepth 1 ! -name configuration.yaml -exec rm -rf {} + \
    || fail "Could not clear $STATE_DIR/. It may be partly removed; import again once the cause is fixed."
  find "$incoming" -mindepth 1 -maxdepth 1 -exec mv {} "$STATE_DIR"/ \; \
    || fail "Could not move the unpacked files into $STATE_DIR/. Import again once the cause is fixed."

  echo "Starting the stack..."
  docker compose up -d

  local port
  port=$(grep -E '^HA_PORT=' .env | tail -n 1 | cut -d= -f2- | tr -d '\r"')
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
