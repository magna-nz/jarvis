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
# or leave it anywhere shared. Git ignores any .tar.gz or .tgz in deploy/; an
# archive with another name or in another place is yours to keep out.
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
  local found=0
  [ -f "$STATE_DIR/.storage/onboarding" ] && return 0
  [ -e "$STATE_DIR/.storage/auth" ] || return 1
  [ -r "$STATE_DIR/.storage/auth" ] || return 0
  grep -q '"is_owner": *true' "$STATE_DIR/.storage/auth" 2>/dev/null || found=$?
  # 1 is grep's "no match". Anything else means the file could not be read
  # properly, which is treated like an account.
  [ "$found" -ne 1 ]
}

# Stops the script if Docker cannot say; guessing "stopped" would let a live
# database be packed or overwritten.
ha_is_running() {
  local running
  # Warnings go to stderr and are dropped, so they are not mistaken for a
  # container id.
  running=$(docker compose ps -q --status running homeassistant 2>/dev/null) \
    || fail "Could not ask Docker whether Home Assistant is running. Run 'docker compose ps' here to see why."
  [ -n "$running" ]
}

# Packs the state directory into $1. Home Assistant must be stopped.
# Left out, at the top level only: configuration.yaml (it comes from git), the
# logs and the lock file. The top-level entries are listed by name rather than
# filtered with tar's --exclude, which BSD and GNU tar match differently: BSD
# tar would also drop files of those names deeper down.
pack() {
  local archive=$1 item name
  local items=()
  [ ! -e "$archive" ] || fail "$archive already exists. Choose another name."
  for item in "$STATE_DIR"/* "$STATE_DIR"/.[!.]* "$STATE_DIR"/..?*; do
    [ -e "$item" ] || [ -L "$item" ] || continue
    name=$(basename "$item")
    case "$name" in
      configuration.yaml|home-assistant.log*|.ha_run.lock) continue ;;
    esac
    items+=("./$name")
  done
  [ "${#items[@]}" -gt 0 ] || fail "There is nothing in $STATE_DIR/ to pack."
  # COPYFILE_DISABLE stops macOS tar adding "._" files other systems trip over.
  if ! COPYFILE_DISABLE=1 tar -czf "$archive" -C "$STATE_DIR" "${items[@]}"; then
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

# Moves everything directly inside $1 into $2. With a third argument,
# configuration.yaml stays where it is. Returns non-zero if any move fails.
move_contents() {
  local from=$1 to=$2 keep=${3:-} item
  for item in "$from"/* "$from"/.[!.]* "$from"/..?*; do
    [ -e "$item" ] || [ -L "$item" ] || continue
    if [ -n "$keep" ] && [ "$(basename "$item")" = configuration.yaml ]; then
      continue
    fi
    mv "$item" "$to"/ || return 1
  done
}

# Runs when an import ends, however it ends.
finish_import() {
  rm -rf "$incoming"
  # Empty unless something went wrong after the previous files were moved
  # aside. Files are never deleted here.
  if [ -n "$outgoing" ] && ! rmdir "$outgoing" 2>/dev/null; then
    if [ "$swapped" = yes ]; then
      echo "The imported state is in place. The state it replaced is kept in deploy/${outgoing#./}; delete that directory once Home Assistant runs." >&2
    else
      echo "Some of the previous files are still in deploy/${outgoing#./}. Move them back into $STATE_DIR/ by hand before starting Home Assistant." >&2
    fi
  fi
  if [ "$restart_on_exit" = yes ]; then
    echo "Starting Home Assistant again..."
    docker compose start homeassistant || true
  fi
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
  outgoing=""
  swapped=no
  restart_on_exit=no
  trap finish_import EXIT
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
    # From here until the new state is in place and started, any exit starts
    # Home Assistant again on whatever state is then in the directory.
    restart_on_exit=yes
  fi

  # Checked again now that Home Assistant has written everything out: an
  # account may have been created while this was running.
  if has_account && [ "$force" != yes ]; then
    fail "An account was created on this machine while the import was starting. Nothing was changed. Add --force to replace it."
  fi
  if [ -d "$STATE_DIR/.storage" ]; then
    if has_account || [ "$force" = yes ]; then
      local backup
      backup=jarvis-ha-state-replaced-$(date +%Y%m%d-%H%M%S).tar.gz
      echo "Backing up the current setup to $backup..."
      pack "$backup"
    else
      echo "This machine has a blank Home Assistant with no account; replacing it."
    fi
  fi

  # Swap: move the current files aside, move the new ones in. If either half
  # fails, everything is moved back, so the directory is never left mixed.
  echo "Replacing $STATE_DIR/ with the archive's contents..."
  mkdir -p "$STATE_DIR"
  outgoing=$(mktemp -d ./ha-outgoing.XXXXXX)
  if ! move_contents "$STATE_DIR" "$outgoing" keep-configuration; then
    move_contents "$outgoing" "$STATE_DIR" || true
    fail "Could not move the current files out of $STATE_DIR/ (are they owned by another user?). They were put back and nothing was changed."
  fi
  if ! move_contents "$incoming" "$STATE_DIR"; then
    move_contents "$STATE_DIR" "$incoming" keep-configuration || true
    move_contents "$outgoing" "$STATE_DIR" || true
    fail "Could not move the unpacked files into $STATE_DIR/. The previous files were put back and nothing was changed."
  fi

  swapped=yes

  echo "Starting the stack..."
  docker compose up -d \
    || fail "The state was imported but the stack did not start. Fix the cause above and run: docker compose up -d"
  restart_on_exit=no
  rm -rf "$outgoing"
  outgoing=""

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
