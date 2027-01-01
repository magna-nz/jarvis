#!/usr/bin/env bash
# Sets up the platform on a new machine: checks Docker and Ollama, creates
# .env, pulls the model, starts Home Assistant, Whisper and Piper, checks that
# every part can reach the parts it talks to, then configures Home Assistant
# (account, integrations, voice pipeline) with configure-ha.py. Safe to run
# again; it changes nothing that is already done.
#
# It asks for the Home Assistant username and password. To run it unattended,
# set HA_USERNAME and HA_PASSWORD in the environment. SKIP_CONFIGURE=1 leaves
# Home Assistant alone, for when its setup will be imported with
# move-state.sh instead. With no terminal, no account and no SKIP_CONFIGURE,
# it fails rather than report a half-finished setup as done.
#
# macOS and Linux: ./setup.sh
# Windows:         run it from Git Bash, with Docker Desktop running.
#
# Everything printed is also appended, with times, to deploy/setup.log. Each
# network check says what it tried, from where, what answered and how long it
# took, so a blocked route (a firewall, a VLAN rule) shows up by name.

set -euo pipefail

# The account, if given in the environment. The password is copied into a
# variable that is not exported and removed from the environment before
# anything else runs, so no command started below inherits it.
{ set +x; } 2>/dev/null
ha_username=${HA_USERNAME:-}
ha_password=${HA_PASSWORD:-}
unset HA_PASSWORD

cd "$(dirname "$0")"

# Git Bash on Windows rewrites arguments that look like Unix paths before
# Docker sees them, which breaks paths inside containers. These turn that off.
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'

LOG_FILE=${LOG_FILE:-setup.log}
# How long to wait for the first start, which downloads the Whisper model and
# the Piper voice.
WAIT_SECONDS=${WAIT_SECONDS:-900}
# How long one network check may take before it counts as blocked.
CHECK_SECONDS=${CHECK_SECONDS:-10}

now()  { date '+%Y-%m-%d %H:%M:%S'; }
say()  { printf '\n[%s] ==> %s\n' "$(now)" "$*"; }
log()  { printf '[%s]     %s\n' "$(now)" "$*"; }
# To stderr, so the message survives when fail is reached inside $( ).
fail() { printf '\n[%s] FAILED: %s\n' "$(now)" "$*" >&2; exit 1; }

# Problems that do not stop the run are collected and listed at the end.
problems=()
problem() { log "PROBLEM: $*"; problems+=("$*"); }

# Reads one value from .env without running the file as a script. Quotes
# around the value are dropped, as Compose drops them. A variable of the same
# name in the shell's environment is not looked at, though Compose would
# prefer it: keep settings in .env.
# env_get_or <name> <default>: for settings that may be absent from .env.
env_get_or() {
  local value
  value=$(grep -E "^$1=" .env | tail -n 1 | cut -d= -f2- | tr -d '\r' || true)
  case "$value" in
    \"*\") value=${value#\"}; value=${value%\"} ;;
    \'*\') value=${value#\'}; value=${value%\'} ;;
  esac
  printf '%s' "${value:-$2}"
}

env_get() {
  local value
  value=$(grep -E "^$1=" .env | tail -n 1 | cut -d= -f2- | tr -d '\r')
  case "$value" in
    \"*\") value=${value#\"}; value=${value%\"} ;;
    \'*\') value=${value#\'}; value=${value%\'} ;;
  esac
  [ -n "$value" ] || fail "$1 is not set in deploy/.env. Compare it with .env.example."
  printf '%s' "$value"
}

# token_state <file> <Home Assistant's address>: prints "works" if Home
# Assistant accepts the token in the file, "refused" if it says no or the file
# does not hold one token, and "unknown" if it could not be asked. Only
# "refused" is a reason to replace a token: replacing revokes the old one.
# The token reaches curl on its standard input, through the shell's own
# printf, so it is on no command line; -q keeps curl from reading a .curlrc,
# which could ask it to trace the request, token and all, into the log.
token_state() {
  local token code
  [ -f "$1" ] || { echo refused; return 0; }
  [ -r "$1" ] || { echo unknown; return 0; }
  # Exactly one word in the file, as the orchestrator reads it: space around
  # it and a Windows line ending are not part of the token.
  token=$(tr -d '\r' <"$1" 2>/dev/null | awk 'NF { words += NF; token = $1 } END { if (words == 1) print token }')
  case $token in
    ''|*[!A-Za-z0-9._~+/=-]*) echo refused; return 0 ;;
  esac
  code=$(printf 'header = "Authorization: Bearer %s"\n' "$token" \
    | curl -q -s --noproxy '*' -o /dev/null -m "$CHECK_SECONDS" -w '%{http_code}' --config - "$2/api/" 2>/dev/null || true)
  case $code in
    200) echo works ;;
    401) echo refused ;;
    *) echo unknown ;;
  esac
}

# Runs a command, logging it and each line it prints.
run() {
  log "\$ $*"
  "$@" 2>&1 | sed 's/^/        /'
}

# Logs the outcome of one HTTP check and returns whether it passed. An answer
# only counts if its status is 2xx or 3xx: a 403 or 500 means the request
# arrived but the service refused or failed it.
report_http() {
  local status=$1 out=$2 code
  out=$(printf '%s' "$out" | tr '\n' ' ')
  if [ "$status" -ne 0 ]; then
    log "  no answer (curl exit $status): $out"
    return 1
  fi
  # The status from curl's own summary, wherever it sits among any warnings.
  code=$(printf '%s' "$out" | sed -n 's/.*HTTP \([0-9][0-9][0-9]\) from .*/\1/p')
  case "$code" in
    2*|3*) log "  ok: $out"; return 0 ;;
    *) log "  answered with an error: $out"; return 1 ;;
  esac
}

# An HTTP request from this machine. Logs the address that answered, the
# status and the time taken, or curl's own reason for failing.
check_http() {
  local url=$1 out status
  log "GET $url   (from this machine, ${CHECK_SECONDS}s limit)"
  status=0
  out=$(curl -sS --noproxy '*' -o /dev/null -m "$CHECK_SECONDS" \
    -w 'HTTP %{http_code} from %{remote_ip}:%{remote_port} in %{time_total}s' "$url" 2>&1) || status=$?
  report_http "$status" "$out"
}

# The same request made from inside the Home Assistant container, which is
# the route Home Assistant itself uses.
check_http_from_ha() {
  local url=$1 out status
  log "GET $url   (from inside the homeassistant container, ${CHECK_SECONDS}s limit)"
  status=0
  out=$(docker compose exec -T homeassistant curl -sS --noproxy '*' -o /dev/null -m "$CHECK_SECONDS" \
    -w 'HTTP %{http_code} from %{remote_ip}:%{remote_port} in %{time_total}s' "$url" 2>&1) || status=$?
  report_http "$status" "$out"
}

# A plain TCP connection from this machine, for the published Whisper and
# Piper ports. They speak the Wyoming protocol, not HTTP, so only the
# connection is judged: curl reports a connect time only if one was made.
check_tcp() {
  local host=$1 port=$2 connected
  log "TCP $host:$port   (from this machine, ${CHECK_SECONDS}s limit)"
  connected=$(curl -s --noproxy '*' -o /dev/null --connect-timeout "$CHECK_SECONDS" -m "$CHECK_SECONDS" \
    -w '%{time_connect}' "http://$host:$port/" 2>/dev/null || true)
  case "$connected" in
    *[1-9]*) log "  ok: connected in ${connected}s"; return 0 ;;
  esac
  log "  no connection"
  return 1
}

# A plain TCP connection from inside the Home Assistant container. Whisper
# and Piper speak the Wyoming protocol, not HTTP, so this is their check.
check_tcp_from_ha() {
  local host=$1 port=$2 out status
  log "TCP $host:$port   (from inside the homeassistant container, ${CHECK_SECONDS}s limit)"
  status=0
  out=$(docker compose exec -T homeassistant python3 -c "
import socket, sys, time
start = time.time()
try:
    s = socket.create_connection((sys.argv[1], int(sys.argv[2])), float(sys.argv[3]))
    print('connected to %s:%s in %.3fs' % (s.getpeername()[0], s.getpeername()[1], time.time() - start))
except Exception as e:
    print('%s: %s after %.3fs' % (type(e).__name__, e, time.time() - start))
    sys.exit(1)
" "$host" "$port" "$CHECK_SECONDS" 2>&1) || status=$?
  if [ "$status" -eq 0 ]; then log "  ok: $out"; else log "  no connection: $out"; fi
  return "$status"
}

show_addresses() {
  if command -v ip >/dev/null 2>&1; then
    ip -4 -o addr show 2>/dev/null | awk '{print $2, $4}'
  elif command -v ifconfig >/dev/null 2>&1; then
    ifconfig 2>/dev/null | awk '/^[a-z0-9]+:/ {name=$1} /inet / {print name, $2}'
  elif command -v ipconfig >/dev/null 2>&1; then
    ipconfig 2>/dev/null | grep -i 'IPv4' || true
  else
    echo "(no tool found to list addresses)"
  fi
}

main() {
  say "Setup started. Log: deploy/$LOG_FILE"

  # --- This machine -----------------------------------------------------------
  say "This machine"
  log "System: $(uname -srm)"
  log "Host name: $(hostname)"
  log "IPv4 addresses:"
  show_addresses | sed 's/^/        /'

  # --- Docker -----------------------------------------------------------------
  say "Checking Docker"
  command -v docker >/dev/null 2>&1 \
    || fail "Docker is not installed. Install Docker Desktop: https://docs.docker.com/get-docker/"
  docker compose version >/dev/null 2>&1 \
    || fail "Docker Compose v2 is missing. Update Docker Desktop."
  docker info >/dev/null 2>&1 \
    || fail "Docker is installed but not running. Start Docker Desktop and run this again."
  command -v curl >/dev/null 2>&1 || fail "curl is not installed."
  log "Docker $(docker version --format '{{.Server.Version}}'), $(docker compose version | head -n 1)"

  # --- .env -------------------------------------------------------------------
  say "Checking .env"
  if [ -f .env ]; then
    log "Using the existing deploy/.env."
  else
    cp .env.example .env
    log "Created deploy/.env from .env.example."
    log "TZ is set to Etc/UTC. Edit deploy/.env to set your timezone, then run"
    log "'docker compose up -d' again to apply it."
  fi

  local bind ha_port whisper_port piper_port ollama_ip ollama_port ollama_model key
  bind=$(env_get BIND_ADDRESS)
  ha_port=$(env_get HA_PORT)
  whisper_port=$(env_get WHISPER_PORT)
  piper_port=$(env_get PIPER_PORT)
  ollama_ip=$(env_get OLLAMA_HOST_IP)
  ollama_port=$(env_get OLLAMA_PORT)
  ollama_model=$(env_get OLLAMA_MODEL)
  # Optional, so an .env written before the orchestrator existed still works.
  orchestrator_port=$(env_get_or ORCHESTRATOR_PORT 8700)
  orchestrator_ip=$(env_get_or ORCHESTRATOR_HOST_IP host-gateway)
  log "Settings in use:"
  local value
  for key in BIND_ADDRESS HA_IMAGE HA_PORT TZ WHISPER_IMAGE WHISPER_PORT WHISPER_MODEL \
             WHISPER_LANGUAGE PIPER_IMAGE PIPER_PORT PIPER_VOICE \
             OLLAMA_HOST_IP OLLAMA_PORT OLLAMA_MODEL; do
    value=$(env_get "$key")
    log "  $key=$value"
  done
  log "  ORCHESTRATOR_HOST_IP=$orchestrator_ip"
  log "  ORCHESTRATOR_PORT=$orchestrator_port"
  # Where this machine reaches the published ports. They listen on
  # BIND_ADDRESS; localhost reaches them unless that is one specific address.
  local host=localhost
  case "$bind" in
    127.0.0.1|0.0.0.0) ;;
    *) host=$bind; log "Published ports are checked at $host, the BIND_ADDRESS." ;;
  esac
  if [ "$bind" = "127.0.0.1" ]; then
    log "BIND_ADDRESS is 127.0.0.1: the services answer on this machine only."
    log "Nothing else on the network, a puck included, can reach them."
  fi

  # --- Ollama and the model ----------------------------------------------------
  if [ "$ollama_ip" = "host-gateway" ]; then
    say "Checking Ollama on this machine"
    command -v ollama >/dev/null 2>&1 \
      || fail "Ollama is not installed. Install it from https://ollama.com/download and run this again."
    check_http "http://localhost:$ollama_port/api/version" \
      || fail "Ollama is installed but not answering on port $ollama_port. Start the Ollama app and run this again."
    say "Pulling the model $ollama_model (skipped if it is already here)"
    # Progress bars are left out of the log.
    # OLLAMA_HOST points the ollama command at the same server that was just
    # checked, which matters when OLLAMA_PORT is not the default.
    log "\$ OLLAMA_HOST=127.0.0.1:$ollama_port ollama pull $ollama_model"
    OLLAMA_HOST="127.0.0.1:$ollama_port" ollama pull "$ollama_model" >/dev/null 2>&1 \
      || fail "'ollama pull $ollama_model' failed. Run it by hand to see why."
    OLLAMA_HOST="127.0.0.1:$ollama_port" run ollama list
  else
    say "Checking Ollama on $ollama_ip"
    check_http "http://$ollama_ip:$ollama_port/api/version" \
      || fail "Ollama at $ollama_ip:$ollama_port did not answer from this machine. Check that it is running there, that it listens on the network (OLLAMA_HOST=0.0.0.0), and that no firewall or VLAN rule blocks TCP $ollama_port from this machine to $ollama_ip."
    local tags
    tags=$(curl -sS --noproxy '*' -m "$CHECK_SECONDS" "http://$ollama_ip:$ollama_port/api/tags" 2>/dev/null || true)
    if grep -q "\"$ollama_model\"" <<<"$tags"; then
      log "Ollama has the model $ollama_model."
    else
      problem "Ollama at $ollama_ip does not have $ollama_model. On that machine run: ollama pull $ollama_model"
    fi
  fi

  # --- The containers -----------------------------------------------------------
  say "Starting Home Assistant, Whisper and Piper"
  run docker compose up -d

  say "Waiting for Whisper and Piper (the first start downloads their models)"
  local deadline service container status last code
  deadline=$(( $(date +%s) + WAIT_SECONDS ))
  for service in whisper piper; do
    last=""
    while :; do
      container=$(docker compose ps -q "$service")
      status=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$container" 2>/dev/null || echo missing)
      if [ "$status" != "$last" ]; then log "$service: $status"; last=$status; fi
      case "$status" in
        healthy|running) break ;;
      esac
      if [ "$(date +%s)" -ge "$deadline" ]; then
        log "Last lines from $service:"
        docker compose logs --tail 40 "$service" 2>&1 | sed 's/^/        /'
        fail "$service is still '$status' after $WAIT_SECONDS seconds. See Troubleshooting in deploy/README.md."
      fi
      sleep 5
    done
  done

  say "Waiting for Home Assistant"
  while :; do
    code=$(curl -s --noproxy '*' -o /dev/null -m "$CHECK_SECONDS" -w '%{http_code}' "http://$host:$ha_port/" || true)
    case "$code" in
      2*|3*) break ;;
    esac
    if [ "$(date +%s)" -ge "$deadline" ]; then
      log "Last lines from homeassistant:"
      docker compose logs --tail 40 homeassistant 2>&1 | sed 's/^/        /'
      fail "Home Assistant is not answering on port $ha_port."
    fi
    log "Home Assistant: not answering yet (HTTP $code)"
    sleep 5
  done
  log "Home Assistant: answering"

  # --- Can each part reach the others? --------------------------------------------
  say "Checking the published ports from this machine"
  check_http "http://$host:$ha_port/" \
    || problem "Home Assistant does not answer on $host:$ha_port."
  check_tcp "$host" "$whisper_port" \
    || problem "Whisper's published port $host:$whisper_port does not accept a connection."
  check_tcp "$host" "$piper_port" \
    || problem "Piper's published port $host:$piper_port does not accept a connection."
  run docker compose ps --format 'table {{.Service}}\t{{.Status}}\t{{.Ports}}'

  say "Checking what Home Assistant can reach"
  log "ollama.internal, as the homeassistant container sees it:"
  docker compose exec -T homeassistant getent hosts ollama.internal 2>&1 | sed 's/^/        /' \
    || problem "The name ollama.internal does not resolve inside the homeassistant container."
  check_http_from_ha "http://ollama.internal:$ollama_port/api/version" \
    || problem "Home Assistant cannot reach Ollama at ollama.internal:$ollama_port. If Ollama is on another machine or VLAN, allow TCP $ollama_port from this machine to it and make Ollama listen on the network (OLLAMA_HOST=0.0.0.0). An HTTP 403 means the request arrived but Ollama refused the name."
  check_tcp_from_ha whisper 10300 \
    || problem "Home Assistant cannot reach Whisper at whisper:10300 on the Docker network."
  check_tcp_from_ha piper 10200 \
    || problem "Home Assistant cannot reach Piper at piper:10200 on the Docker network."
  # Not a problem if it is down: Home Assistant then asks Ollama directly,
  # as it did before there was an orchestrator.
  log "the Jarvis agent, as the homeassistant container sees it:"
  if docker compose exec -T homeassistant test -f /config/custom_components/jarvis/manifest.json; then
    log "  ok: /config/custom_components/jarvis is there"
  else
    log "  NOT there: /config/custom_components/jarvis has no manifest.json. Home Assistant cannot load the Jarvis agent. JARVIS_COMPONENT_DIR must point at homeassistant/custom_components/jarvis in this repo."
  fi
  # Compared as configure-ha.py compares it: in any case.
  if [ "$(printf '%s' "${USE_ORCHESTRATOR:-auto}" | tr '[:upper:]' '[:lower:]')" = no ]; then
    log "USE_ORCHESTRATOR=no: the orchestrator is not looked for; Home Assistant will ask Ollama directly"
  elif check_http_from_ha "http://orchestrator.internal:$orchestrator_port/healthz"; then
    log "something answers at the orchestrator's address; Home Assistant checks that it is the orchestrator before using it"
  else
    log "The orchestrator is not answering at orchestrator.internal:$orchestrator_port."
    log "That is fine for now: Home Assistant will ask Ollama directly. To use the"
    log "orchestrator, start it (cd ../orchestrator && uv run jarvis-orchestrator)"
    log "and run this again. On Linux it must also listen beyond its own machine:"
    log "ORCHESTRATOR_HOST=0.0.0.0, or the Docker bridge address."
  fi

  if [ "${#problems[@]}" -gt 0 ]; then
    say "Result"
    log "The services started, with ${#problems[@]} problem(s):"
    local p
    for p in "${problems[@]}"; do log "  - $p"; done
    log "Home Assistant was not configured. Fix these and run this again."
    log "The full record is in deploy/$LOG_FILE."
    exit 1
  fi
  log "Everything answered."

  # --- Home Assistant's own setup ---------------------------------------------------
  say "Configuring Home Assistant"
  # Home Assistant lists its first-run steps at /api/onboarding, and removes
  # that page (404) once all of them are done.
  local has_account=no onboarding
  onboarding=$(curl -s --noproxy '*' -m "$CHECK_SECONDS" -w '\nHTTP %{http_code}' "http://$host:$ha_port/api/onboarding" || true)
  case "$onboarding" in
    *'"step":"user","done":true'*|*'HTTP 404') has_account=yes ;;
  esac
  log "Home Assistant has an account already: $has_account"

  if [ "${SKIP_CONFIGURE:-}" = 1 ]; then
    log "Skipped, because SKIP_CONFIGURE=1."
    finish_without_configuring "$host:$ha_port"
    return
  fi

  if [ -z "$ha_username" ] || [ -z "$ha_password" ]; then
    if [ ! -t 0 ]; then
      fail "Home Assistant is not configured: there is no terminal to ask for the account on, and HA_USERNAME and HA_PASSWORD are not set. Set them, or set SKIP_CONFIGURE=1 to leave Home Assistant alone. The services are up."
    fi
    # Prompts go to the terminal only, so nothing typed reaches the log.
    if [ "$has_account" = yes ]; then
      printf 'Home Assistant already has an account. Log in with it.\n' >/dev/tty
    else
      printf 'Choose the Home Assistant account you will log in with.\n' >/dev/tty
    fi
    printf '(Press Enter at the username to skip this and configure by hand.)\n' >/dev/tty
    if [ -z "$ha_username" ]; then
      printf 'Username: ' >/dev/tty
      IFS= read -r ha_username </dev/tty
    fi
    if [ -z "$ha_username" ]; then
      log "Skipped at the username prompt."
      finish_without_configuring "$host:$ha_port"
      return
    fi
    local again
    printf 'Password: ' >/dev/tty
    IFS= read -rs ha_password </dev/tty
    printf '\n' >/dev/tty
    if [ "$has_account" = no ]; then
      printf 'Password again: ' >/dev/tty
      IFS= read -rs again </dev/tty
      printf '\n' >/dev/tty
      [ "$ha_password" = "$again" ] || fail "The two passwords did not match. Nothing was created. Run this again."
    fi
    [ -n "$ha_password" ] || fail "The password was empty. Nothing was created. Run this again."
  fi

  # The password goes to the script on its standard input. It is never put on
  # a command line or into another process's environment, so it does not show
  # in the process list or the log.
  local ha_tz whisper_language piper_voice configured=yes
  ha_tz=$(env_get TZ)
  whisper_language=$(env_get WHISPER_LANGUAGE)
  piper_voice=$(env_get PIPER_VOICE)
  # The orchestrator switches devices through Home Assistant's own tool
  # server, and needs a token for it. The token is kept in a file beside the
  # orchestrator, readable only by you and ignored by git. It is made once:
  # a run that finds a token there which still works leaves it alone.
  local token_file tools_file token_dir token_in_container="" use_orchestrator state new_token
  use_orchestrator=$(printf '%s' "${USE_ORCHESTRATOR:-auto}" | tr '[:upper:]' '[:lower:]')
  case $use_orchestrator in
    auto|yes|no) ;;
    *) fail "USE_ORCHESTRATOR must be auto, yes or no." ;;
  esac
  token_file=${HA_TOKEN_FILE:-../orchestrator/ha-token}
  tools_file=${TOOLS_FILE:-../orchestrator/tools.toml}
  token_dir=$(cd "$(dirname "$token_file")" 2>/dev/null && pwd -P || true)
  if [ "$use_orchestrator" = no ]; then
    log "USE_ORCHESTRATOR=no: no token is made for the orchestrator"
  elif [ -d "$token_file" ] || [ "$token_file" -ef "$tools_file" ] || [ "$(basename "$token_file")" = "$(basename "$tools_file")" ]; then
    fail "HA_TOKEN_FILE must name a file for the token alone: not a directory, and not the tools file."
  elif [ -z "$token_dir" ]; then
    problem "There is no directory for $token_file, so the orchestrator has no token for Home Assistant's tools. Set HA_TOKEN_FILE to a file in a directory that exists."
  else
    state=$(token_state "$token_file" "http://$host:$ha_port")
    case $state in
      works) log "the orchestrator's token in $token_file still works; it is kept" ;;
      unknown) log "Could not check the orchestrator's token in $token_file just now. It is kept as it is." ;;
      *)
        log "the orchestrator has no working token for Home Assistant; one will be made"
        token_in_container="/tmp/jarvis-orchestrator-token.$$"
        # Also if this is interrupted: the token must not stay in the container.
        container_token=$token_in_container
        trap 'docker compose exec -T homeassistant rm -f "$container_token" "$container_token.part" >/dev/null 2>&1 || true' EXIT
        trap 'exit 130' INT TERM
        docker compose exec -T homeassistant rm -f "$token_in_container" "$token_in_container.part" >/dev/null 2>&1 || true
        ;;
    esac
  fi

  log "\$ docker compose cp configure-ha.py homeassistant:/tmp/configure-ha.py"
  docker compose cp configure-ha.py homeassistant:/tmp/configure-ha.py >/dev/null 2>&1 \
    || fail "Could not copy configure-ha.py into the homeassistant container."
  log "\$ docker compose exec homeassistant python3 /tmp/configure-ha.py"
  log "(lines from here to the result are timed by the container's clock)"
  printf '%s\n' "$ha_password" | docker compose exec -T \
    -e "HA_USERNAME=$ha_username" \
    -e "HA_PASSWORD_ON_STDIN=1" \
    -e "TZ=$ha_tz" \
    -e "WHISPER_LANGUAGE=$whisper_language" \
    -e "PIPER_VOICE=$piper_voice" \
    -e "OLLAMA_PORT=$ollama_port" \
    -e "OLLAMA_MODEL=$ollama_model" \
    -e "ORCHESTRATOR_PORT=$orchestrator_port" \
    -e "USE_ORCHESTRATOR=${USE_ORCHESTRATOR:-auto}" \
    -e "TEST_ROOM=${TEST_ROOM:-}" \
    -e "TEST_LIGHT_AREAS=${TEST_LIGHT_AREAS:-}" \
    -e "TOOLS_TOKEN_FILE=$token_in_container" \
    homeassistant python3 /tmp/configure-ha.py \
    || configured=no

  # The new token is collected whether or not the rest finished, since Home
  # Assistant already holds it, and its copy in the container is removed.
  # It is read into a file mktemp has just made: new, ours alone, and not a
  # link someone left in its place. The script leaves a token only when it
  # is whole, so anything found there is one.
  if [ -n "$token_in_container" ]; then
    new_token=$(mktemp "$token_dir/.ha-token.XXXXXX" 2>/dev/null || true)
    if [ -n "$new_token" ] \
        && docker compose exec -T homeassistant cat "$token_in_container" >"$new_token" 2>/dev/null \
        && [ -s "$new_token" ] && chmod 600 "$new_token" && mv -f "$new_token" "$token_file"; then
      log "the orchestrator's new token is in $token_file, readable only by you"
    else
      [ -z "$new_token" ] || rm -f "$new_token" || true
      [ "$configured" = no ] || problem "The token made for the orchestrator could not be put in $token_file. Run this again."
    fi
    docker compose exec -T homeassistant rm -f "$token_in_container" "$token_in_container.part" >/dev/null 2>&1 \
      || problem "The copy of the orchestrator's token inside the Home Assistant container ($token_in_container) could not be removed. Remove it by hand."
  fi
  [ "$configured" = yes ] \
    || fail "Configuring Home Assistant did not finish. The lines above say where it stopped. It is safe to run this again."

  # The orchestrator's list of tool servers. Made if there is none; one that
  # exists is the user's and is never changed.
  if [ "$use_orchestrator" != no ] && [ -n "$token_dir" ]; then
    local tools_url="http://$host:$ha_port/api/mcp/assist"
    case "$token_dir/$(basename "$token_file")" in
      *'"'*|*'\'*)
        problem "The path to the orchestrator's token has a quote or a backslash in it, so $tools_file was not written. Move the repository or set HA_TOKEN_FILE."
        tools_file="" ;;
    esac
    if [ -z "$tools_file" ]; then
      :
    elif [ ! -e "$tools_file" ] && [ ! -L "$tools_file" ]; then
      # noclobber: if the file appears in this instant, it is not overwritten.
      (set -C; cat >"$tools_file") <<TOML || problem "Could not write $tools_file."
# Written by deploy/setup.sh, which never changes this file once it exists.
# It is yours to edit: see tools.toml.example for what can go here.

# Home Assistant's own tool server, limited to the devices exposed to Assist.
[servers.home-assistant]
url = "$tools_url"
# The token setup.sh made for the orchestrator. Ignored by git.
token_file = "$token_dir/$(basename "$token_file")"
# The tools offered to the LLM, by Home Assistant's names for them. A short
# list keeps a small model quick and accurate; add to it as you need more.
# Leave the line out to offer everything Home Assistant has.
only = [
    "intent__HassTurnOn",
    "intent__HassTurnOff",
    "light__HassLightSet",
    "homeassistant__GetLiveContext",
]

# Reminders: "remind me at six to ring Mum". The orchestrator keeps them and
# this lets the LLM set, list and cancel them. A reminder that falls due is
# spoken or shown through the Home Assistant above.
[servers.reminders]
command = "jarvis-tool-reminders"
# Where the orchestrator listens, for the tool to call it back.
env = { JARVIS_URL = "http://127.0.0.1:$orchestrator_port" }
TOML
      if [ -s "$tools_file" ]; then
        log "wrote $tools_file, which connects the orchestrator to Home Assistant's tools and to reminders"
        log "Restart the orchestrator to pick it up."
      fi
    elif grep -q '^\[servers\.home-assistant\]' "$tools_file"; then
      log "$tools_file already has a home-assistant server; it is left as it is"
      if ! grep -q '^\[servers\.reminders\]' "$tools_file"; then
        log "It has no reminders server. To be able to ask for reminders, add to it:"
        log "    [servers.reminders]"
        log "    command = \"jarvis-tool-reminders\""
        log "    env = { JARVIS_URL = \"http://127.0.0.1:$orchestrator_port\" }"
      fi
    else
      log "$tools_file exists and has no home-assistant server. It is left as it is."
      log "To connect Home Assistant's tools, add to it:"
      log "    [servers.home-assistant]"
      log "    url = \"$tools_url\""
      log "    token_file = \"$token_dir/$(basename "$token_file")\""
    fi
  fi

  say "Result"
  if [ "${#problems[@]}" -gt 0 ]; then
    log "Home Assistant is configured, with ${#problems[@]} problem(s) connecting its tools to the orchestrator:"
    local p
    for p in "${problems[@]}"; do log "  - $p"; done
    log "The full record is in deploy/$LOG_FILE."
    exit 1
  fi
  log "Everything is set up. Open http://$host:$ha_port, log in, click the"
  log "Assist icon at the top right and type a question."
  log "The full record is in deploy/$LOG_FILE."
}

finish_without_configuring() {
  say "Result"
  log "The services are up. Home Assistant itself is not configured. Either:"
  log "  - run ./setup.sh again from a terminal and give it an account"
  log "  - bring the setup from another machine:  ./move-state.sh import <archive>"
  log "  - or do it by hand: steps 4 to 8 in deploy/README.md,"
  log "    starting at http://$1"
}

# Everything goes to the screen and the log file. pipefail keeps main's exit
# status.
main 2>&1 | tee -a "$LOG_FILE"
