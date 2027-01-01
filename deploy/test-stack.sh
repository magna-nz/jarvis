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
# The agent is mounted from the repo, wherever the copy of deploy/ is.
export JARVIS_COMPONENT_DIR="$here/../homeassistant/custom_components/jarvis"

work=$(mktemp -d "${TMPDIR:-/tmp}/jarvis-test.XXXXXX")
# Docker on macOS shares /private/var, not the /var symlink to it.
work=$(cd "$work" && pwd -P)
passed=0

made_alias=no
orchestrator_pid=
stop_orchestrator() {
  [ -n "$orchestrator_pid" ] || return 0
  kill "$orchestrator_pid" 2>/dev/null || true
  wait "$orchestrator_pid" 2>/dev/null || true
  orchestrator_pid=
}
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
has "the run's login was revoked" "this run's login was revoked"
lacks_secret "the password is not in the output" "$password"
out=$(cat setup.log); lacks_secret "the password is not in setup.log" "$password"

step "Run again"
expect_ok "a second run succeeds" setup_as "$user" "$password"
has "it logs in with the same password" "logged in"
has "nothing is recreated" "already exists with these settings"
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
configure() {
  printf '%s\n' "$password" | docker compose exec -T \
    -e HA_USERNAME="$user" -e HA_PASSWORD_ON_STDIN=1 -e OLLAMA_MODEL="$1" \
    -e PIPER_VOICE="$voice" homeassistant python3 /tmp/configure-ha.py
}
expect_ok "configuring with another model succeeds" configure "$alias_model"
has "a new agent is made for it" "adding conversation agent 'Jarvis ($alias_model)'"
has "the pipeline is pointed at it" "voice pipeline 'Jarvis' updated"
has "the old model's agent is removed" "removed the earlier agent 'Jarvis ($model)'"
has "the new model answered" "answer: "
expect_ok "configuring with the first model again succeeds" configure "$model"
has "the second model's agent is removed" "removed the earlier agent 'Jarvis ($alias_model)'"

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
start_orchestrator() {
  ( cd "$here/../orchestrator" && exec env ORCHESTRATOR_PORT="$ORCHESTRATOR_PORT" \
      LLM_MODEL="$model" TOOLS_CONFIG= uv run jarvis-orchestrator ) >>"$orchestrator_log" 2>&1 &
  orchestrator_pid=$!
  local i
  for i in $(seq 1 60); do
    [ "$(curl -s -o /dev/null -m 2 -w '%{http_code}' "http://127.0.0.1:$ORCHESTRATOR_PORT/healthz")" = 200 ] && return 0
    kill -0 "$orchestrator_pid" 2>/dev/null || return 1
    sleep 1
  done
  return 1
}
turns() { grep -c ' turn {' "$orchestrator_log" || true; }
start_orchestrator && ok "the orchestrator started on port $ORCHESTRATOR_PORT" \
  || { out=$(cat "$orchestrator_log"); die "the orchestrator did not start"; }
room="Test Kitchen"
expect_ok "setup succeeds" env TEST_ROOM="$room" HA_USERNAME="$user" HA_PASSWORD="$password" ./setup.sh
has "setup saw the orchestrator from inside Home Assistant" "the orchestrator answers, so questions will go through it"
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

step "With the orchestrator stopped"
stop_orchestrator
before=$(turns)
expect_fail "setup fails, because the question gets no answer" setup_as "$user" "$password"
has "the agent is kept" "the agent is kept as it is"
has "the failure is the agent's spoken one" "Sorry, I can't reach my brain right now."
has "and it says to start the orchestrator" "check that it is running"
expect_ok "USE_ORCHESTRATOR=no goes back to Ollama" env USE_ORCHESTRATOR=no HA_USERNAME="$user" HA_PASSWORD="$password" ./setup.sh
has "the Jarvis agent is left in place" "it is left alone, unused"
has "the pipeline goes back to the Ollama agent" "voice pipeline 'Jarvis' updated"
has "and Ollama answers" "the answer came from Ollama directly"
[ "$(turns)" -eq "$before" ] && ok "nothing reached the stopped orchestrator" || die "the orchestrator's log grew"

step "Help from another directory"
expect_ok "move-state.sh --help works from elsewhere" bash -c "cd / && '$work/move-state.sh' --help"
has "it prints the usage" "move-state.sh import <archive>"
