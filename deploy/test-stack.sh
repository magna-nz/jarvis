#!/usr/bin/env bash
# End-to-end test of setup.sh, configure-ha.py and move-state.sh.
#
# It copies deploy/ to a temporary directory and runs a second, throwaway
# stack there under the Compose project "jarvis-test" on its own ports, with a
# generated account. The real stack, its .env and its state are not touched.
# Everything it starts is removed at the end, pass or fail.
#
# It also runs a real orchestrator from ../orchestrator on its own port, to
# test the Jarvis agent end to end: a typed question reaching the
# orchestrator with its room, and what happens when the orchestrator is down.
#
# Needs what setup.sh needs: Docker running, Ollama running with the model in
# .env.example pulled; and uv, to run the orchestrator. Takes a few minutes; the first run downloads the
# Whisper model and Piper voice again into the test project's own volumes.
#
#   ./test-stack.sh
#   KEEP=1 ./test-stack.sh      leave the test stack up for a look around

set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)

# Exported for the whole script, so every docker compose call below, the
# cleanup included, acts on the test project and never on the real one.
export COMPOSE_PROJECT_NAME=jarvis-test
# Anything else that could point Compose at the real stack's files is cleared.
unset COMPOSE_FILE COMPOSE_ENV_FILES COMPOSE_PROFILES COMPOSE_PROJECT_DIRECTORY
HA_PORT=${TEST_HA_PORT:-18123}
WHISPER_PORT=${TEST_WHISPER_PORT:-11300}
PIPER_PORT=${TEST_PIPER_PORT:-11200}
ORCHESTRATOR_PORT=${TEST_ORCHESTRATOR_PORT:-18700}
case $ORCHESTRATOR_PORT in
  ''|*[!0-9]*|0*|8700)
    echo "TEST_ORCHESTRATOR_PORT must be a port number, and not 8700: that is where a real orchestrator listens." >&2
    exit 1 ;;
esac
# These would otherwise win over the test's own .env, or change what setup.sh
# does, and could point the test at an orchestrator that is really in use.
unset ORCHESTRATOR_HOST_IP ORCHESTRATOR_URL USE_ORCHESTRATOR TEST_ROOM TEST_LIGHT_AREAS
# An inherited log path could be a real file; the test's log stays in its own directory.
unset LOG_FILE
for port in "$HA_PORT" "$WHISPER_PORT" "$PIPER_PORT"; do
  case $port in
    ''|*[!0-9]*|0*|8700|8123|10300|10200)
      echo "The test's ports must be port numbers, and not the ones the real services use." >&2
      exit 1 ;;
  esac
done
export ORCHESTRATOR_PORT
# Where the test's orchestrator listens. Docker Desktop reaches this machine's
# own address; on Linux a container reaches the host at the bridge's gateway.
ORCHESTRATOR_HOST=${TEST_ORCHESTRATOR_HOST:-127.0.0.1}
if [ -z "${TEST_ORCHESTRATOR_HOST:-}" ] && [ "$(uname -s)" = Linux ]; then
  ORCHESTRATOR_HOST=$(docker network inspect bridge -f '{{(index .IPAM.Config 0).Gateway}}' 2>/dev/null || true)
  ORCHESTRATOR_HOST=${ORCHESTRATOR_HOST:-127.0.0.1}
fi
# The agent is mounted from the repo, wherever the copy of deploy/ is.
export JARVIS_COMPONENT_DIR="$here/../homeassistant/custom_components/jarvis"

work=$(mktemp -d "${TMPDIR:-/tmp}/jarvis-test.XXXXXX")
# Docker on macOS shares /private/var, not the /var symlink to it.
work=$(cd "$work" && pwd -P)
passed=0

made_alias=no
orchestrator_pid=
# Stops the orchestrator this script started, and only that: by its pid.
# Asked first, then killed, so a stuck one cannot hold up the clean-up.
stop_orchestrator() {
  [ -n "$orchestrator_pid" ] || return 0
  local i
  kill "$orchestrator_pid" 2>/dev/null || true
  for i in $(seq 1 30); do
    kill -0 "$orchestrator_pid" 2>/dev/null || break
    sleep 0.5
  done
  kill -9 "$orchestrator_pid" 2>/dev/null || true
  wait "$orchestrator_pid" 2>/dev/null || true
  orchestrator_pid=
}
listening() { (exec 3<>"/dev/tcp/$1/$2") 2>/dev/null; }
cleanup() {
  status=$?
  stop_orchestrator
  [ "$made_alias" = no ] || ollama rm "$alias_model" >/dev/null 2>&1 \
    || { echo "CLEANUP FAILED: could not remove the Ollama model $alias_model." >&2; status=1; }
  if [ "${KEEP:-}" = 1 ]; then
    echo
    echo "KEEP=1: the test stack is left up in $work on port $HA_PORT."
    echo "Remove it with: (cd $work && COMPOSE_PROJECT_NAME=jarvis-test docker compose down -v) && rm -rf $work"
  elif (cd "$work" && docker compose down -v >/dev/null 2>&1); then
    rm -rf "$work"
  else
    echo "CLEANUP FAILED: the test stack may still be up. Remove it with:" >&2
    echo "  (cd $work && COMPOSE_PROJECT_NAME=jarvis-test docker compose down -v) && rm -rf $work" >&2
    status=1
  fi
  echo
  if [ "$status" -eq 0 ]; then
    echo "PASSED: $passed checks."
  else
    echo "FAILED after $passed passing checks."
  fi
  exit "$status"
}
trap cleanup EXIT

step() { printf '\n--- %s\n' "$*"; }
ok()   { passed=$((passed + 1)); printf '    ok: %s\n' "$*"; }
die()  { printf '    NOT OK: %s\n' "$*" >&2; [ -z "${out:-}" ] || printf '%s\n' "$out" | tail -n 25 >&2; exit 1; }

# expect_ok / expect_fail <description> <command...>: runs it, keeps its
# output in $out, and checks the exit status.
expect_ok()   { local what=$1; shift; if out=$("$@" 2>&1); then ok "$what"; else die "$what (it failed)"; fi; }
expect_fail() { local what=$1; shift; if out=$("$@" 2>&1); then die "$what (it succeeded)"; else ok "$what"; fi; }
has()         { grep -qF -- "$2" <<<"$out" && ok "$1" || die "$1 (did not find: $2)"; }
lacks()       { grep -qF -- "$2" <<<"$out" && die "$1 (found: $2)" || ok "$1"; }
# For secrets: compared inside the shell, so the value is on no command line.
lacks_secret() { if [[ $out == *"$2"* ]]; then out=""; die "$1"; else ok "$1"; fi; }
# Runs setup.sh with an account. The password is in its environment only,
# never among its arguments.
setup_as() { HA_USERNAME=$1 HA_PASSWORD=$2 ./setup.sh </dev/null; }
# The same with one more setting, e.g. setup_with USE_ORCHESTRATOR=no user password.
setup_with() { local setting=$1; shift; ( export "$setting"; setup_as "$@" ); }

listening "$ORCHESTRATOR_HOST" "$ORCHESTRATOR_PORT" \
  && die "something is already listening on $ORCHESTRATOR_HOST:$ORCHESTRATOR_PORT; the test will not talk to it. Set TEST_ORCHESTRATOR_PORT to a free port."

step "Preparing a copy in $work"
mkdir -p "$work/homeassistant"
cp "$here"/compose.yaml "$here"/.env.example "$here"/setup.sh "$here"/move-state.sh \
   "$here"/configure-ha.py "$work"/
cp "$here"/homeassistant/configuration.yaml "$work"/homeassistant/
sed -e "s/^HA_PORT=.*/HA_PORT=$HA_PORT/" \
    -e "s/^WHISPER_PORT=.*/WHISPER_PORT=\"$WHISPER_PORT\"/" \
    -e "s/^PIPER_PORT=.*/PIPER_PORT=$PIPER_PORT/" \
    -e "s/^ORCHESTRATOR_PORT=.*/ORCHESTRATOR_PORT=$ORCHESTRATOR_PORT/" "$work/.env.example" >"$work/.env"
cd "$work"
# Where setup.sh keeps the orchestrator's token and tool list: here, not in
# the real orchestrator/.
mkdir -p "$work/orchestrator-run"
export HA_TOKEN_FILE="$work/orchestrator-run/ha-token"
export TOOLS_FILE="$work/orchestrator-run/tools.toml"
user=tester
model=$(grep -E '^OLLAMA_MODEL=' .env | cut -d= -f2-)
voice=$(grep -E '^PIPER_VOICE=' .env | cut -d= -f2-)
alias_model=jarvis-test-alias:latest
password=$(head -c 18 /dev/urandom | base64 | tr -d '/+=')
# Leading and trailing spaces must survive the trip to Home Assistant.
password=" $password "
ha() { curl -s -o /dev/null -m 10 -w '%{http_code}' "http://localhost:$HA_PORT$1"; }
wait_for_ha() {
  local i
  for i in $(seq 1 60); do [ "$(ha /manifest.json)" = 200 ] && return 0; sleep 3; done
  return 1
}

step "Services only"
expect_ok "SKIP_CONFIGURE=1 brings the services up" env SKIP_CONFIGURE=1 ./setup.sh
has "the published Whisper port is tested (quoted value in .env)" "TCP localhost:$WHISPER_PORT"
has "the published Piper port is tested" "TCP localhost:$PIPER_PORT"
[ "$(grep -c 'ok: connected in' <<<"$out")" -ge 2 ] && ok "both published ports accepted a connection" \
  || die "the published ports did not both connect"
has "Home Assistant is left unconfigured" "Home Assistant itself is not configured"
has "the Jarvis agent is mounted into Home Assistant" "ok: /config/custom_components/jarvis is there"
has "a missing orchestrator is reported, not treated as a fault" "The orchestrator is not answering at orchestrator.internal:$ORCHESTRATOR_PORT"

step "No terminal and no account"
expect_fail "setup fails rather than claim success" ./setup.sh </dev/null
has "it says why" "HA_USERNAME and HA_PASSWORD are not set"

step "Fresh configuration"
expect_ok "setup creates the account and configures Home Assistant" setup_as "$user" "$password"
has "the account was created" "account created"
has "the pipeline was created" "voice pipeline 'Jarvis' created"
has "the LLM answered through the pipeline" "answer: "
has "without an orchestrator the Jarvis agent is not added" "Home Assistant will ask Ollama directly until then."
has "and the answer is Ollama's own" "the answer came from Ollama directly"
has "Home Assistant answers a simple command itself" "Home Assistant answered that itself, before the agent"
has "Home Assistant's tool server was added" "added the tool server"
has "a token was made for the orchestrator" "made the token 'Jarvis orchestrator'"
[ -z "$(ls -A "$work/orchestrator-run" | grep -v -e '^ha-token$' -e '^tools.toml$' || true)" ] \
  && ok "no part-written token is left beside it" || die "something else was left beside the token"
[ -z "$(docker compose exec -T homeassistant sh -c 'ls /tmp/jarvis-orchestrator-token.* 2>/dev/null' || true)" ] \
  && ok "no copy of the token is left in the container" || die "the token was left in the container"
grep -q '"intent__HassTurnOff",' "$TOOLS_FILE" && [ "$(grep -c '^    "' "$TOOLS_FILE")" -eq 4 ] \
  && ok "it offers the short list of tools" || die "tools.toml does not have the short list"
[ -s "$HA_TOKEN_FILE" ] && ok "the token is in its file" || die "there is no token file"
[ "$(ls -l "$HA_TOKEN_FILE" | cut -c1-10)" = "-rw-------" ] && ok "only its owner can read it" \
  || die "the token file can be read by others"
lacks_secret "the token is not in the output" "$(cat "$HA_TOKEN_FILE")"
grep -q '^\[servers\.home-assistant\]' "$TOOLS_FILE" && ok "the orchestrator's tool list was written" \
  || die "tools.toml was not written"
grep -q '^\[servers\.reminders\]' "$TOOLS_FILE" && grep -q '^command = "jarvis-tool-reminders"$' "$TOOLS_FILE" \
  && ok "the reminders tool is in it" || die "tools.toml does not have the reminders tool"
tools_before=$(cksum <"$TOOLS_FILE")
grep -qF "/api/mcp/assist" "$TOOLS_FILE" && ok "it uses only the part of the tool server for exposed devices" \
  || die "tools.toml does not point at the Assist tools"
has "the run's login was revoked" "this run's login was revoked"
lacks_secret "the password is not in the output" "$password"
out=$(cat setup.log); lacks_secret "the password is not in setup.log" "$password"
lacks_secret "the token is not in setup.log" "$(cat "$HA_TOKEN_FILE")"
first_token=$(cat "$HA_TOKEN_FILE")

step "Run again"
expect_ok "a second run succeeds" setup_as "$user" "$password"
has "it logs in with the same password" "logged in"
has "nothing is recreated" "already exists with these settings"
has "the tool server is not added twice" "the tool server (Model Context Protocol Server) is already added"
has "the token is kept" "still works; it is kept"
[ "$(cat "$HA_TOKEN_FILE")" = "$first_token" ] && ok "the token file is unchanged" || die "the token was replaced"
has "the tool list is left alone" "already has a home-assistant server"
[ "$(cksum <"$TOOLS_FILE")" = "$tools_before" ] && ok "and is the same, byte for byte" || die "tools.toml was changed by a second run"
expect_fail "the password without its leading and trailing spaces is refused" \
  setup_as "$user" "${password# }"
has "because the login was refused" "refused the login"

step "A changed model"
# The same model under a second name, so nothing is downloaded. setup.sh would
# try to pull it, so configure-ha.py is run directly, as setup.sh runs it.
if ollama show "$alias_model" >/dev/null 2>&1; then
  die "the Ollama model $alias_model already exists; the test will not overwrite or remove it"
fi
ollama cp "$model" "$alias_model" >/dev/null
made_alias=yes
configure_through() { use_orchestrator=auto configure "$@"; }
configure() {
  printf '%s\n' "$password" | docker compose exec -T \
    -e HA_USERNAME="$user" -e HA_PASSWORD_ON_STDIN=1 -e OLLAMA_MODEL="$1" \
    -e USE_ORCHESTRATOR="${use_orchestrator:-no}" -e ORCHESTRATOR_PORT="$ORCHESTRATOR_PORT" \
    -e PIPER_VOICE="$voice" homeassistant python3 /tmp/configure-ha.py
}
expect_ok "configuring with another model succeeds" configure "$alias_model"
has "a new agent is made for it" "adding conversation agent 'Jarvis ($alias_model)'"
has "the pipeline is pointed at it" "voice pipeline 'Jarvis' updated"
has "the old model's agent is removed" "removed the earlier agent 'Jarvis ($model)'"
has "the new model answered" "answer: "
expect_ok "configuring with the first model again succeeds" configure "$model"
has "the second model's agent is removed" "removed the earlier agent 'Jarvis ($alias_model)'"

step "An agent setup did not make"
# Which agents are setup's own is what its record says, not what they are
# called. Emptying the record makes the next agent one it did not make.
record=/config/.jarvis-setup.json
docker compose exec -T homeassistant test -s "$record" && ok "setup keeps a record of the agents it made" \
  || die "there is no record at $record"
expect_ok "configuring with another model succeeds" configure "$alias_model"
docker compose exec -T homeassistant sh -c "echo '{\"ollama_agents\": {}}' >$record"
expect_ok "configuring with the first model succeeds" configure "$model"
has "the look-alike is named" "'Jarvis ($alias_model)' was not made by this script; it is left alone"
has "and the pipeline's move off it is noted" "is not one of ours; left alone"
lacks "it is not removed" "removed the earlier agent"
expect_ok "configuring with its model uses it" configure "$alias_model"
has "it is used as it is" "already exists; it was not made by this script"
lacks "no second one is made" "adding conversation agent"
has "setup's own agent for the first model is removed" "removed the earlier agent 'Jarvis ($model)'"
# A setup from before the record was kept: the agent in use is taken on.
docker compose exec -T homeassistant rm -f "$record"
expect_ok "configuring with no record succeeds" configure "$alias_model"
has "the agent in use is noted as setup's own" "noting it as made by this script"
expect_ok "configuring with the first model again succeeds" configure "$model"
has "and so it is removed when the model changes" "removed the earlier agent 'Jarvis ($alias_model)'"
# A record that cannot be read: nothing is removed.
expect_ok "configuring with another model succeeds" configure "$alias_model"
docker compose exec -T homeassistant sh -c "echo 'not json' >$record"
expect_ok "configuring with a damaged record succeeds" configure "$model"
has "it says the record cannot be read" "cannot be read"
lacks "and removes nothing" "removed the earlier agent"
has "not even after making a new agent" "the record could not be read at the start of this run; no agent is removed"
has "the first model's agent is made and recorded afresh" "adding conversation agent 'Jarvis ($model)'"
docker compose exec -T homeassistant grep -q ollama_agents "$record" && ok "the record is readable again" \
  || die "the record was not rewritten"
# From here on 'Jarvis ($alias_model)' is an agent setup did not make.
# The file itself, not only what is in it: a rewrite replaces the file.
sum_before=$(docker compose exec -T homeassistant sh -c "cksum $record; ls -i $record")
expect_ok "configuring again with nothing changed succeeds" configure "$model"
[ "$(docker compose exec -T homeassistant sh -c "cksum $record; ls -i $record")" = "$sum_before" ] \
  && ok "the record is not touched by a run that changes nothing" || die "the record changed"
lacks "and nothing is removed" "removed the earlier agent"
# A run that stopped between making an agent and writing it down: the record
# says one was being made, and the agent with that name is taken as setup's own.
entry=$(docker compose exec -T homeassistant python3 -c "import json; print(next(iter(json.load(open('$record'))['ollama_agents'])))")
docker compose exec -T homeassistant sh -c "echo '{\"ollama_agents\": {}, \"making\": {\"$entry\": \"Jarvis ($model)\"}}' >$record"
expect_ok "configuring after an unfinished run succeeds" configure "$model"
has "the agent it was making is taken as its own" "was made by an earlier run that did not finish"
docker compose exec -T homeassistant grep -q '"making": {}' "$record" && ok "and the note of it is cleared" \
  || die "the record still says an agent is being made"

step "Run again after Home Assistant restarts"
docker compose restart homeassistant >/dev/null 2>&1
wait_for_ha || die "Home Assistant did not come back after the restart"
[ "$(ha /api/onboarding)" = 404 ] && ok "the onboarding page is gone, as after any restart" \
  || die "expected /api/onboarding to be 404 after the restart"
expect_ok "setup still succeeds" setup_as "$user" "$password"
has "it saw that first-run setup was finished" "first-run setup was finished earlier"

step "Wrong password"
expect_fail "setup fails" setup_as "$user" wrong
has "it says the login was refused" "refused the login"

step "Export"
mkdir -p homeassistant/nested && echo "kept: true" >homeassistant/nested/configuration.yaml
expect_ok "export succeeds" ./move-state.sh export test-state.tar.gz
[ "$(docker compose ps -q --status running homeassistant)" ] && ok "Home Assistant was started again" \
  || die "Home Assistant was left stopped after export"
out=$(tar -tzf test-state.tar.gz)
has "the archive has the state" "./.storage/auth"
lacks "the archive has no logs" "home-assistant.log"
lacks "the archive has no top-level configuration.yaml" "./configuration.yaml"
has "a file of that name deeper down is kept" "./nested/configuration.yaml"
expect_fail "export refuses to overwrite an archive" ./move-state.sh export test-state.tar.gz

step "Import over an existing account"
wait_for_ha || die "Home Assistant did not come back after export"
expect_fail "import refuses without --force" ./move-state.sh import test-state.tar.gz
[ -f homeassistant/.storage/auth ] && ok "the existing state is untouched" || die "state was removed"
echo "not an archive" >bad.tar.gz
expect_fail "import --force refuses a file that is not an archive" ./move-state.sh import bad.tar.gz --force
[ -f homeassistant/.storage/auth ] && ok "the existing state is still untouched" || die "state was removed"
[ "$(docker compose ps -q --status running homeassistant)" ] && ok "Home Assistant is still running" \
  || die "Home Assistant was left stopped after a refused import"
# Something made after the export, so a real import must remove it.
touch homeassistant/made-after-export
expect_ok "import --force succeeds" ./move-state.sh import test-state.tar.gz --force
[ ! -e homeassistant/made-after-export ] && ok "the state really was replaced" \
  || die "the import left the old state in place"
[ -s homeassistant/.jarvis-setup.json ] && ok "the record of setup's own agents came with it" \
  || die "the record of agents was not in the archive"
[ -f homeassistant/configuration.yaml ] && ok "configuration.yaml was kept" \
  || die "configuration.yaml was removed"
ls jarvis-ha-state-replaced-*.tar.gz >/dev/null 2>&1 && ok "the replaced setup was backed up" \
  || die "no backup was made"
[ -z "$(ls -d ha-incoming.* ha-outgoing.* 2>/dev/null)" ] && ok "no working directory is left behind" \
  || die "ha-incoming.* or ha-outgoing.* was left behind"
wait_for_ha || die "Home Assistant did not start on the imported state"
expect_ok "the imported account works" setup_as "$user" "$password"

step "With the orchestrator running"
command -v uv >/dev/null 2>&1 || die "uv is not installed; it is needed to run the orchestrator"
orchestrator_log="$work/orchestrator.log"
ollama_port=$(grep -E '^OLLAMA_PORT=' .env | cut -d= -f2-)
# Run from an empty directory with its settings given here, so that it reads
# neither orchestrator/.env nor orchestrator/tools.toml: the test must not
# start the tool servers, or use the LLM address, of a real setup.
( cd "$here/../orchestrator" && uv sync --quiet ) || die "uv could not prepare the orchestrator"
"$here/../orchestrator/.venv/bin/python" -c 'import sys, tomllib; tomllib.load(open(sys.argv[1], "rb"))' "$TOOLS_FILE" \
  && ok "the tool list setup wrote is valid" || die "tools.toml is not valid TOML"
start_orchestrator() {
  ( cd "$work/orchestrator-run" && exec env \
      ORCHESTRATOR_HOST="$ORCHESTRATOR_HOST" ORCHESTRATOR_PORT="$ORCHESTRATOR_PORT" \
      LLM_BASE_URL="http://127.0.0.1:$ollama_port/v1" LLM_MODEL="$model" LLM_API_KEY= \
      TOOLS_CONFIG= LOG_LEVEL=info HA_URL= REMINDERS_FILE=reminders.db \
      "$here/../orchestrator/.venv/bin/jarvis-orchestrator" ) >>"$orchestrator_log" 2>&1 &
  orchestrator_pid=$!
  disown "$orchestrator_pid"  # so the shell does not announce its end
  local i
  for i in $(seq 1 60); do
    kill -0 "$orchestrator_pid" 2>/dev/null || return 1
    if [ "$(curl -s -o /dev/null -m 2 -w '%{http_code}' "http://$ORCHESTRATOR_HOST:$ORCHESTRATOR_PORT/healthz")" = 200 ]; then
      # Still ours: had it failed to take the port, it would have exited.
      sleep 1
      kill -0 "$orchestrator_pid" 2>/dev/null && return 0
      return 1
    fi
    sleep 1
  done
  return 1
}
turns() { grep -c ' turn {' "$orchestrator_log" || true; }
start_orchestrator && ok "the orchestrator started on port $ORCHESTRATOR_PORT" \
  || { out=$(cat "$orchestrator_log"); die "the orchestrator did not start"; }
room="Test Kitchen"
in_rooms() {
  ( export TEST_ROOM="$room" TEST_LIGHT_AREAS="light.kitchen_lights=Kitchen,light.bed_light=Bedroom"
    setup_as "$@" )
}
expect_ok "setup succeeds" in_rooms "$user" "$password"
has "setup reached the orchestrator from inside Home Assistant" "something answers at the orchestrator's address"
has "the Jarvis agent was added" "added the Jarvis agent: 'Jarvis'"
has "the pipeline was moved to it" "conversation_engine: conversation.jarvis"
has "the pipeline was updated" "voice pipeline 'Jarvis' updated"
lacks "the Ollama agent is kept as the fallback" "removed the earlier agent"
has "the question was handled by the Jarvis agent" "handled by: conversation.jarvis"
has "and answered through the orchestrator" "the answer came through the orchestrator"
has "Home Assistant still answers a simple command itself" "Home Assistant answered that itself, before the agent"
has "a question from a device in a room was answered" "answer from '$room': "
out=$(cat "$orchestrator_log")
has "the typed question reached the orchestrator" ' turn {"outcome": "ok"'
has "a question from a device arrived with its room" "\"room\": \"$room\""
[ "$(turns)" -eq 2 ] && ok "the simple command never reached the orchestrator (2 turns, not 3)" \
  || die "expected 2 turns in the orchestrator's log, found $(turns)"

expect_ok "a second run succeeds" setup_as "$user" "$password"
has "the agent is not added twice" "the Jarvis agent is already added"
has "it is checked against the orchestrator" "the orchestrator answers there"
has "nothing is recreated" "already exists with these settings"
has "it still answers through the orchestrator" "the answer came through the orchestrator"

# A changed model while the pipeline is on the Jarvis agent: the old model's
# agent was never the pipeline's, and is removed all the same.
expect_ok "configuring with another model succeeds" configure_through "$alias_model"
has "the pipeline stays on the Jarvis agent" "conversation_engine: conversation.jarvis"
has "the old model's agent is removed" "removed the earlier agent 'Jarvis ($model)'"
expect_ok "configuring with the first model again succeeds" configure_through "$model"
has "its agent is made again" "adding conversation agent 'Jarvis ($model)'"
lacks "the agent setup did not make is still left alone" "removed the earlier agent"

step "Switching a demo light through the orchestrator"
# The token goes to curl on its standard input, never on a command line.
with_token() {
  printf 'header = "Authorization: Bearer %s"\n' "$(tr -d '\r\n' <"$HA_TOKEN_FILE")" \
    | curl -q -s -m 10 --config - "$@"
}
light() { with_token "http://localhost:$HA_PORT/api/states/$1" | sed -n 's/.*"state":"\([a-z]*\)".*/\1/p'; }
switch() {
  with_token -o /dev/null -H 'Content-Type: application/json' -d "{\"entity_id\": \"$2\"}" \
    "http://localhost:$HA_PORT/api/services/light/turn_$1"
  local i
  for i in $(seq 1 10); do [ "$(light "$2")" = "$1" ] && return 0; sleep 0.5; done
  return 1
}
jarvis_ask() {
  "$here/../orchestrator/.venv/bin/jarvis" ask --quiet \
    --url "http://$ORCHESTRATOR_HOST:$ORCHESTRATOR_PORT" "$@"
}
# asked_until <light> <state> <what to ask...>: a real model is answering, so
# it is given three goes before the light not changing counts against it.
asked_until() {
  local entity=$1 state=$2 i; shift 2
  for i in 1 2 3; do
    out=$(jarvis_ask "$@" 2>&1 || true)
    sleep 1
    [ "$(light "$entity")" = "$state" ] && return 0
  done
  return 1
}
connected=no
for i in $(seq 1 60); do
  if curl -s -m 2 "http://$ORCHESTRATOR_HOST:$ORCHESTRATOR_PORT/healthz" | grep -q '"home-assistant": *"connected"'; then
    connected=yes; break
  fi
  sleep 1
done
[ "$connected" = yes ] && ok "the orchestrator is connected to Home Assistant's tools, with the token from the file" \
  || { out=$(tail -n 20 "$orchestrator_log"); die "the orchestrator did not connect to Home Assistant's tools"; }
switch on light.kitchen_lights && switch on light.bed_light || die "could not switch the demo lights on to begin with"
asked_until light.kitchen_lights off "Turn off the kitchen lights" \
  && ok "a typed request switched the demo light off" || die "the kitchen lights are still on"
[ "$(light light.bed_light)" = on ] && ok "the light in the other room was left alone" \
  || die "the bed light was switched off too"
switch on light.kitchen_lights || die "could not switch the kitchen lights back on"
asked_until light.bed_light off --room Bedroom "Turn off the light" \
  && ok "'the light', asked from the bedroom, meant the bedroom's" || die "the bed light is still on"
[ "$(light light.kitchen_lights)" = on ] && ok "and not the kitchen's" || die "the kitchen lights were switched off too"
# The same words from the other room: ignoring the room cannot pass both.
switch on light.bed_light || die "could not switch the bed light back on"
asked_until light.kitchen_lights off --room Kitchen "Turn off the light" \
  && ok "the same words from the kitchen meant the kitchen's" || die "the kitchen lights are still on"
[ "$(light light.bed_light)" = on ] && ok "and not the bedroom's" || die "the bed light was switched off too"
switch on light.kitchen_lights || die "could not switch the kitchen lights back on"
asked_until light.bed_light off --room Bedroom "Turn off the lamp" \
  && ok "'the lamp' is the light in the room" || die "the bed light is still on after 'the lamp'"
[ "$(light light.kitchen_lights)" = on ] && ok "and only that one" || die "the kitchen lights were switched off too"
out=$(cat "$orchestrator_log")
has "the orchestrator's log shows Home Assistant's tool doing it" '"name": "home_assistant__intent_HassTurnOff", "ms": '

step "A reminder through the orchestrator to Home Assistant"
curl -s -m 2 "http://$ORCHESTRATOR_HOST:$ORCHESTRATOR_PORT/healthz" | grep -q '"reminders": *"connected"' \
  && ok "the reminders tool server is running" \
  || { out=$(tail -n 20 "$orchestrator_log"); die "the reminders tool server is not connected"; }
has "reminders are delivered through Home Assistant" "reminders through Home Assistant"
reminders() { curl -s -m 5 "http://$ORCHESTRATOR_HOST:$ORCHESTRATOR_PORT/v1/reminders?state=$1"; }
# The id of the one reminder in a state that is about the oven and was asked
# from the kitchen; nothing if there is not exactly one.
the_reminder() {
  reminders "$1" | "$here/../orchestrator/.venv/bin/python" -c '
import json, sys
found = [r["id"] for r in json.load(sys.stdin)["reminders"]
         if "oven" in r["text"].lower() and r["room"] == "Kitchen"]
print(found[0] if len(found) == 1 else "")' 2>/dev/null || true
}
# A real model is answering, so it is given three goes to set one.
reminder_id=""
for i in 1 2 3; do
  out=$(jarvis_ask --room Kitchen "Remind me in one minute to check the oven" 2>&1 || true)
  reminder_id=$(the_reminder pending)
  [ -n "$reminder_id" ] && break
done
[ -n "$reminder_id" ] && ok "a typed request set a reminder, with the room it was asked from" \
  || { out=$(reminders all); die "no reminder was set"; }
# It is kept in a file, so the orchestrator can be stopped while it waits.
stop_orchestrator
start_orchestrator && ok "the orchestrator was restarted with the reminder waiting" \
  || { out=$(cat "$orchestrator_log"); die "the orchestrator did not start again"; }
[ "$(the_reminder pending)" = "$reminder_id" ] && ok "the reminder is still there after the restart" \
  || { out=$(reminders all); die "the reminder did not survive the restart"; }
delivered=no
for i in $(seq 1 100); do
  if grep -q " reminder {\"id\": $reminder_id, \"state\": \"delivered\", \"how\": \"notified\"" "$orchestrator_log"; then delivered=yes; break; fi
  sleep 1
done
[ "$delivered" = yes ] && ok "it fired, and Home Assistant took it as a notification" \
  || { out=$(tail -n 20 "$orchestrator_log"); die "the reminder was not delivered through Home Assistant"; }
[ "$(the_reminder delivered)" = "$reminder_id" ] && ok "and it is recorded as delivered, not waiting" \
  || { out=$(reminders all); die "the reminder is not recorded as delivered"; }
out=$(cat "$orchestrator_log")
lacks "what the reminder said is not in the orchestrator's log" "check the oven"
lacks_secret "the token is not in the orchestrator's log" "$(cat "$HA_TOKEN_FILE")"

step "With the orchestrator stopped"
stop_orchestrator
listening "$ORCHESTRATOR_HOST" "$ORCHESTRATOR_PORT" && die "the orchestrator is still listening after being stopped"
ok "the orchestrator is stopped"
before=$(turns)
expect_ok "setup still succeeds" setup_as "$user" "$password"
has "it says the orchestrator is not answering" "The orchestrator is not answering at http://orchestrator.internal:$ORCHESTRATOR_PORT"
has "the Jarvis agent is kept" "The Jarvis agent is kept, unused."
has "the pipeline goes back to the Ollama agent" "voice pipeline 'Jarvis' updated"
has "and Ollama answers" "the answer came from Ollama directly"
lacks "no agent is removed" "removed the earlier agent"
expect_fail "USE_ORCHESTRATOR=yes fails rather than fall back" setup_with USE_ORCHESTRATOR=yes "$user" "$password"
has "because the orchestrator is not answering" "FAILED: The orchestrator is not answering"
expect_ok "USE_ORCHESTRATOR=no does not look for it" setup_with USE_ORCHESTRATOR=no "$user" "$password"
has "the Jarvis agent is left in place" "it is left alone, unused"
has "nothing is changed" "already exists with these settings"
[ "$(turns)" -eq "$before" ] && ok "nothing reached the stopped orchestrator" || die "the orchestrator's log grew"

step "With the orchestrator back"
start_orchestrator && ok "the orchestrator started again" \
  || { out=$(cat "$orchestrator_log"); die "the orchestrator did not start again"; }
expect_ok "setup succeeds" setup_as "$user" "$password"
has "the agent is found, not added again" "the Jarvis agent is already added"
has "the pipeline goes back to the Jarvis agent" "conversation_engine: conversation.jarvis"
has "and the answer comes through the orchestrator" "the answer came through the orchestrator"
lacks "the Ollama agent is kept as the fallback" "removed the earlier agent"

step "Help from another directory"
expect_ok "move-state.sh --help works from elsewhere" bash -c "cd / && '$work/move-state.sh' --help"
has "it prints the usage" "move-state.sh import <archive>"
