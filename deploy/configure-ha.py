"""Configures Home Assistant through its API, doing what steps 4 to 8 of
deploy/README.md do by hand:

  - creates the first account, or logs in if one exists
  - adds Whisper and Piper (Wyoming) and Ollama
  - adds an Ollama conversation agent using the model from .env, and
    removes the ones it made for earlier models (it keeps a record of its
    own in Home Assistant's folder, and touches no agent that is not in it)
  - adds the Jarvis agent, which sends what is said to the orchestrator,
    if the orchestrator is running
  - builds the voice pipeline on the Jarvis agent, or on the Ollama agent if
    there is no orchestrator, and makes it the preferred one
  - asks a question through the pipeline and prints the answer
  - checks that Home Assistant still answers simple commands itself
  - adds Home Assistant's own tool server (MCP), through which the
    orchestrator switches devices, and on request makes the orchestrator a
    token for it

Safe to run again: each step is skipped when it is already done.

setup.sh runs this inside the homeassistant container, which has Python and
every library used here. To run it by hand from deploy/:

    docker compose cp configure-ha.py homeassistant:/tmp/configure-ha.py
    docker compose exec -e OLLAMA_MODEL=qwen3:8b -e PIPER_VOICE=en_GB-alan-medium \
        homeassistant python3 /tmp/configure-ha.py

Settings come from the environment (see SETTINGS below). The password is asked
for, or read from standard input when HA_PASSWORD_ON_STDIN=1 (which is how
setup.sh passes it), or taken from HA_PASSWORD. It is never printed or stored.

These are the calls Home Assistant's own pages make. They are not a published
interface and can change between releases, so re-test this after changing
HA_IMAGE. Last checked against Home Assistant 2026.11.1.
"""

import asyncio
import contextlib
import getpass
import json
import os
import re
import sys
import time
from datetime import datetime

import aiohttp

SETTINGS = {
    # name: default
    "HA_URL": "http://localhost:8123",  # as seen from where this runs
    "HA_USERNAME": "",
    "HA_PASSWORD": "",
    "HA_PASSWORD_ON_STDIN": "",  # 1: the password is the first line of stdin
    "HA_NAME": "",  # display name; defaults to the username
    "TZ": "",
    "WHISPER_HOST": "whisper",
    "WHISPER_CONTAINER_PORT": "10300",
    "WHISPER_LANGUAGE": "en",
    "PIPER_HOST": "piper",
    "PIPER_CONTAINER_PORT": "10200",
    "PIPER_VOICE": "",
    "OLLAMA_URL": "",  # defaults to http://ollama.internal:$OLLAMA_PORT
    "OLLAMA_PORT": "11434",
    "OLLAMA_MODEL": "",
    "ORCHESTRATOR_URL": "",  # defaults to http://orchestrator.internal:$ORCHESTRATOR_PORT
    "ORCHESTRATOR_PORT": "8700",
    # auto: use the orchestrator if it answers, and Ollama directly if not;
    # yes: fail if it does not answer; no: Home Assistant asks Ollama directly.
    "USE_ORCHESTRATOR": "auto",
    # Where to leave a new long-lived token for the orchestrator: a path in
    # this container. Empty: none is made. setup.sh sets it, collects the
    # file and removes it; the token is never printed.
    "TOOLS_TOKEN_FILE": "",
    # Where this script writes down which Ollama agents it made, so that it
    # only ever removes its own. In Home Assistant's own folder, so it moves
    # with everything else (move-state.sh).
    "SETUP_RECORD_FILE": "/config/.jarvis-setup.json",
    "ASSISTANT_NAME": "Jarvis",
    "ASSISTANT_LANGUAGE": "en",
    "TEST_QUESTION": "What is the capital of France?",
    "TEST_TIMEOUT_SECONDS": "180",
    # Something Home Assistant answers itself, to check it still gets the
    # first go at every sentence. Empty skips the check.
    "LOCAL_QUESTION": "What time is it?",
    # For deploy/test-stack.sh only: puts the Jarvis agent's own device in an
    # area of this name and asks from it, to see the room reach the
    # orchestrator. It adds an area, so it is never set for a real setup.
    "TEST_ROOM": "",
    # For deploy/test-stack.sh only: puts demo devices in areas, as
    # "light.kitchen_lights=Kitchen,light.bed_light=Bedroom".
    "TEST_LIGHT_AREAS": "",
}

# How long Home Assistant may take to answer one websocket message.
WS_SECONDS = 60


def setting(name):
    return os.environ.get(name, "").strip() or SETTINGS[name]


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def say(text):
    print(f"\n[{now()}] ==> {text}", flush=True)


def log(text):
    print(f"[{now()}]     {text}", flush=True)


class Failed(Exception):
    pass


class Refused(Failed):
    """Home Assistant answered and said no (HTTP 4xx): nothing was done."""


class HomeAssistant:
    """The HTTP and websocket calls, with each one logged."""

    def __init__(self, session, url):
        self.session = session
        self.url = url.rstrip("/")
        # Home Assistant wants a client id that is a URL; its own is the page address.
        self.client_id = self.url + "/"
        self.tokens = None
        self.ws = None
        self.ws_id = 0

    @property
    def headers(self):
        if not self.tokens:
            return {}
        return {"Authorization": "Bearer " + self.tokens["access_token"]}

    async def request(self, method, path, *, json=None, form=None, quiet=False, missing_ok=False):
        """One HTTP call. With missing_ok, a 404 returns None instead of failing."""
        started = time.monotonic()
        try:
            async with self.session.request(
                method, self.url + path, json=json, data=form, headers=self.headers
            ) as response:
                text = await response.text()
                took = time.monotonic() - started
                if not quiet:
                    log(f"{method} {path} -> HTTP {response.status} in {took:.2f}s")
                if response.status == 404 and missing_ok:
                    return None
                if response.status >= 400:
                    kind = Refused if response.status < 500 else Failed
                    raise kind(f"{method} {path} returned HTTP {response.status}: {text[:300]}")
                if "json" in response.headers.get("Content-Type", ""):
                    return await response.json()
                return text
        except (aiohttp.ClientError, TimeoutError) as error:
            raise Failed(f"{method} {path} failed: {type(error).__name__}: {error}") from error

    async def receive(self, limit=WS_SECONDS):
        """The next websocket message, or a failure if none comes in time."""
        try:
            # The outer limit bounds the whole wait; the inner one alone is
            # restarted by Home Assistant's keep-alive pings.
            async with asyncio.timeout(limit):
                return await self.ws.receive_json(timeout=limit)
        except TimeoutError:
            raise Failed(
                f"Home Assistant sent nothing on the websocket for {limit:.0f}s."
            ) from None
        except (TypeError, ValueError, aiohttp.ClientError) as error:
            raise Failed(f"The websocket connection was lost: {error}") from error

    async def connect_websocket(self):
        try:
            self.ws = await self.session.ws_connect(self.url + "/api/websocket")
        except (aiohttp.ClientError, TimeoutError) as error:
            raise Failed(f"Could not open the websocket: {error}") from error
        await self.receive()
        await self.ws.send_json({"type": "auth", "access_token": self.tokens["access_token"]})
        reply = await self.receive()
        if reply.get("type") != "auth_ok":
            raise Failed(f"The websocket refused the login: {reply}")
        log(f"websocket connected, Home Assistant {reply.get('ha_version')}")

    async def command(self, type_, **fields):
        """Sends one websocket command and returns its result."""
        self.ws_id += 1
        message_id = self.ws_id
        started = time.monotonic()
        await self.ws.send_json({"id": message_id, "type": type_, **fields})
        while True:
            reply = await self.receive()
            if reply.get("id") == message_id and reply.get("type") == "result":
                break
        took = time.monotonic() - started
        ok = "ok" if reply.get("success") else "failed"
        log(f"ws {type_} -> {ok} in {took:.2f}s")
        if not reply.get("success"):
            raise Failed(f"{type_} failed: {reply.get('error')}")
        return reply.get("result")


async def wait_until_up(ha):
    """Waits for Home Assistant, then returns which first-run steps are done."""
    say(f"Waiting for Home Assistant at {ha.url}")
    deadline = time.monotonic() + 300
    while True:
        try:
            # A page Home Assistant serves with or without an account.
            await ha.request("GET", "/manifest.json", quiet=True)
            break
        except Failed as error:
            if time.monotonic() > deadline:
                raise Failed(f"Home Assistant did not answer within 5 minutes: {error}") from error
            log("not answering yet")
            await asyncio.sleep(5)
    # Home Assistant removes this page once every first-run step is done, so a
    # 404 means there is nothing left to do but log in.
    steps = await ha.request("GET", "/api/onboarding", missing_ok=True)
    if steps is None:
        log("first-run setup was finished earlier")
        return {"user": True, "core_config": True, "analytics": True, "integration": True}
    return {step["step"]: step["done"] for step in steps}


def read_password():
    if setting("HA_PASSWORD_ON_STDIN") == "1":
        return sys.stdin.readline().rstrip("\r\n")
    return os.environ.get("HA_PASSWORD", "")


def ask_credentials(creating):
    """Returns (username, password) from the environment or the terminal."""
    username = setting("HA_USERNAME")
    password = read_password()
    if username and password:
        return username, password
    if not sys.stdin.isatty():
        raise Failed(
            "No account details. Set HA_USERNAME and HA_PASSWORD, or run this from a terminal."
        )
    if creating:
        print("Choose the Home Assistant account you will log in with.")
    else:
        print("Home Assistant already has an account. Log in with it.")
    username = username or input("Username: ").strip()
    password = getpass.getpass("Password: ")
    if creating and getpass.getpass("Password again: ") != password:
        raise Failed("The two passwords did not match. Nothing was created.")
    if not username or not password:
        raise Failed("A username and a password are both needed.")
    return username, password


async def token_from_code(ha, code):
    ha.tokens = await ha.request(
        "POST",
        "/auth/token",
        form={"grant_type": "authorization_code", "code": code, "client_id": ha.client_id},
    )


async def sign_in(ha, done):
    creating = not done.get("user", False)
    username, password = ask_credentials(creating)

    if creating:
        say(f"Creating the account '{username}'")
        reply = await ha.request(
            "POST",
            "/api/onboarding/users",
            json={
                "client_id": ha.client_id,
                "name": setting("HA_NAME") or username,
                "username": username,
                "password": password,
                "language": setting("ASSISTANT_LANGUAGE"),
            },
        )
        await token_from_code(ha, reply["auth_code"])
        log("account created")
    else:
        say(f"Logging in as '{username}'")
        flow = await ha.request(
            "POST",
            "/auth/login_flow",
            json={
                "client_id": ha.client_id,
                "handler": ["homeassistant", None],
                "redirect_uri": ha.client_id,
            },
        )
        reply = await ha.request(
            "POST",
            f"/auth/login_flow/{flow['flow_id']}",
            json={"username": username, "password": password, "client_id": ha.client_id},
        )
        if reply.get("type") != "create_entry":
            raise Failed(f"Home Assistant refused the login: {reply.get('errors')}")
        await token_from_code(ha, reply["result"])
        log("logged in")

    # The remaining first-run screens. Nothing is opted into: analytics stay off.
    bodies = {
        "core_config": {},
        "analytics": {},
        "integration": {"client_id": ha.client_id, "redirect_uri": ha.client_id},
    }
    for step, body in bodies.items():
        if not done.get(step, False):
            await ha.request("POST", f"/api/onboarding/{step}", json=body)
            log(f"first-run step '{step}' finished")


async def sign_out(ha):
    """Each run logs in afresh; do not leave its login behind."""
    if ha.tokens and ha.tokens.get("refresh_token"):
        try:
            await ha.request(
                "POST",
                "/auth/token",
                form={"action": "revoke", "token": ha.tokens["refresh_token"]},
                quiet=True,
            )
            log("this run's login was revoked")
        except Failed as error:
            log(f"could not revoke this run's login: {error}")


async def set_time_zone(ha):
    wanted = setting("TZ")
    if not wanted:
        return
    current = (await ha.command("get_config")).get("time_zone")
    if current == wanted:
        log(f"time zone is already {wanted}")
        return
    await ha.command("config/core/update", time_zone=wanted)
    log(f"time zone changed from {current} to {wanted}")


async def add_integration(ha, handler, data, what):
    """Runs one 'add integration' form and returns the new entry."""
    flow = await ha.request(
        "POST",
        "/api/config/config_entries/flow",
        json={"handler": handler, "show_advanced_options": False},
    )
    reply = await ha.request(
        "POST", f"/api/config/config_entries/flow/{flow['flow_id']}", json=data
    )
    if reply.get("type") != "create_entry":
        if reply.get("flow_id"):
            await ha.request(
                "DELETE", f"/api/config/config_entries/flow/{reply['flow_id']}", quiet=True
            )
        raise Failed(
            f"Home Assistant could not add {what} with {data}: "
            f"{reply.get('errors') or reply.get('reason') or reply.get('type')}. "
            "'cannot_connect' means the Home Assistant container could not reach that address."
        )
    log(f"added {what}: '{reply['title']}'")
    return reply["result"]


async def registry_entity(ha, domain, platform, subentry_id=None, wait=0):
    """The first entity of this kind, e.g. the speech-to-text one Wyoming made."""
    deadline = time.monotonic() + wait
    while True:
        for entity in await ha.command("config/entity_registry/list"):
            if (
                entity["entity_id"].startswith(domain + ".")
                and entity.get("platform") == platform
                and (subentry_id is None or entity.get("config_subentry_id") == subentry_id)
            ):
                return entity["entity_id"]
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(1)


async def ensure_wyoming(ha, domain, host_name, port_name, what):
    entity = await registry_entity(ha, domain, "wyoming")
    if entity:
        log(f"{what} is already added: {entity}")
        return entity
    host, port = setting(host_name), int(setting(port_name))
    log(f"adding {what} at {host}:{port}")
    await add_integration(ha, "wyoming", {"host": host, "port": port}, what)
    entity = await registry_entity(ha, domain, "wyoming", wait=30)
    if not entity:
        raise Failed(f"{what} was added but gave Home Assistant no {domain} engine.")
    log(f"{what} engine: {entity}")
    return entity


class Record:
    """The Ollama agents this script made, read once at the start of a run.

    `agents` is {Ollama entry id: [agent ids]}. `making` is {entry id: the
    name of an agent about to be created}: written before asking Home
    Assistant for it, so that one made in a run that then failed is still
    known as ours the next time. `found` is whether there was a record at
    all, and `readable` whether it could be trusted: from one that cannot be
    read nothing is ours, and nothing is removed for the whole run.
    """

    def __init__(self):
        self.path = setting("SETUP_RECORD_FILE")
        self.agents, self.making = {}, {}
        self.found = self.readable = True
        try:
            with open(self.path) as file:
                kept = json.load(file)
            agents, making = kept["ollama_agents"], kept.get("making", {})
            if not isinstance(agents, dict) or not all(
                isinstance(ids, list) and all(isinstance(i, str) for i in ids)
                for ids in agents.values()
            ):
                raise ValueError("not a list of agent ids for each Ollama")
            if not isinstance(making, dict) or not all(isinstance(n, str) for n in making.values()):
                raise ValueError("not a name for each agent being made")
            # Each id once, in the order written.
            self.agents = {entry: list(dict.fromkeys(ids)) for entry, ids in agents.items()}
            self.making = making
        except FileNotFoundError:
            self.found = False
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as problem:
            self.readable = False
            log(f"the record of agents this script made ({self.path}) cannot be read: {problem}")
            log("no agent is treated as made by this script; none will be removed")

    def write(self):
        part = f"{self.path}.part"
        try:
            # Nothing in it is secret, and move-state.sh must be able to read it.
            with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644), "w") as file:
                json.dump({"ollama_agents": self.agents, "making": self.making}, file, indent=1)
                file.write("\n")
            os.replace(part, self.path)
        except OSError as problem:
            raise Failed(
                f"Could not write the record of agents this script made ({self.path}): {problem}"
            )
        self.found = self.readable = True


async def ensure_ollama(ha):
    model = setting("OLLAMA_MODEL")
    if not model:
        raise Failed("OLLAMA_MODEL is not set.")
    url = setting("OLLAMA_URL") or f"http://ollama.internal:{setting('OLLAMA_PORT')}"
    # The agent is named after its model, so a changed OLLAMA_MODEL makes a new
    # agent rather than silently keeping the old model under the old name.
    prefix = f"{setting('ASSISTANT_NAME')} ("
    agent_name = f"{prefix}{model})"

    # Home Assistant titles an Ollama entry with its address.
    entries = await ha.request("GET", "/api/config/config_entries/entry")
    ollama = [e for e in entries if e["domain"] == "ollama"]
    entry = next((e for e in ollama if e["title"] == url), None)
    for other in ollama:
        if other is not entry:
            log(f"another Ollama is also added and left alone: '{other['title']}'")
    if entry:
        log(f"Ollama is already added: '{entry['title']}'")
    else:
        log(f"adding Ollama at {url}")
        entry = await add_integration(ha, "ollama", {"url": url}, "Ollama")

    record = Record()
    ours = record.agents.setdefault(entry["entry_id"], [])
    subentries = await ha.command("config_entries/subentries/list", entry_id=entry["entry_id"])
    # An earlier run said it was making an agent and stopped before writing
    # down which. If exactly one unrecorded agent has that name it is the
    # one; the note is cleared either way, so it can never claim a later one.
    pending = record.making.pop(entry["entry_id"], None) if record.readable else None
    if record.readable and record.making:
        # A note about another Ollama cannot be settled from here, and one
        # left to wait could claim an agent made by hand much later.
        log("a note of an agent being made for another Ollama is dropped; that agent, if")
        log("it was made, is left alone")
        record.making.clear()
        if not pending:
            record.write()
    if pending:
        made = [
            s
            for s in subentries
            if s["subentry_type"] == "conversation"
            and s["title"] == pending
            and s["subentry_id"] not in ours
        ]
        if len(made) == 1:
            log(f"conversation agent '{pending}' was made by an earlier run that did not finish")
            ours.append(made[0]["subentry_id"])
        elif made:
            log(f"{len(made)} agents are named '{pending}'; which one an earlier run made")
            log("cannot be told, so none is taken as made by this script")
        record.write()
    named = [
        s for s in subentries if s["subentry_type"] == "conversation" and s["title"] == agent_name
    ]
    # Of several with the name, the one this script made is the one used.
    subentry = next((s for s in named if s["subentry_id"] in ours), named[0] if named else None)
    # Which agents are this script's own is a matter of record, not of what
    # they are called: anyone can name an agent "Jarvis (...)".
    for other in subentries:
        if other["subentry_type"] != "conversation" or other is subentry:
            continue
        if other["subentry_id"] in ours:
            # Removed further on, once the pipeline no longer needs it.
            log(f"an agent this script made for another model is there: '{other['title']}'")
        elif other["title"].startswith(prefix):
            log(f"'{other['title']}' was not made by this script; it is left alone")
    if subentry and subentry["subentry_id"] in ours:
        log(f"conversation agent '{agent_name}' already exists")
    elif subentry and not record.found:
        # A setup from before the record was kept. Only the agent for the
        # model in use is taken as ours; any other is left alone for good.
        log(f"conversation agent '{agent_name}' already exists; noting it as made by this script")
        ours.append(subentry["subentry_id"])
        record.write()
    elif subentry:
        log(f"conversation agent '{agent_name}' already exists; it was not made by this script")
        log("it is used, and will never be removed by this script")
    else:
        log(f"adding conversation agent '{agent_name}' with model {model}")
        before = {s["subentry_id"] for s in subentries}
        flow = await ha.request(
            "POST",
            "/api/config/config_entries/subentries/flow",
            json={"handler": [entry["entry_id"], "conversation"]},
        )
        # Fill the form as the page would: every field at its suggested value
        # (context window, history, prompt), then the name and model.
        data = {}
        for field in flow.get("data_schema", []):
            suggested = (field.get("description") or {}).get("suggested_value")
            if suggested is not None:
                data[field["name"]] = suggested
            if field["name"] == "model":
                downloaded = [
                    option["value"]
                    for option in field["selector"]["select"]["options"]
                    if "downloaded" in option["label"]
                ]
                log(f"models Ollama has downloaded: {', '.join(downloaded) or 'none'}")
                if model not in downloaded:
                    raise Failed(
                        f"Ollama does not have the model {model}. Run: ollama pull {model}"
                    )
        data.update({"name": agent_name, "model": model})
        if record.readable:
            # Said before it is done, so a run that stops here is understood.
            record.making[entry["entry_id"]] = agent_name
            record.write()
        log("agent settings: " + ", ".join(f"{k}={v!r}" for k, v in data.items() if k != "prompt"))

        def nothing_was_made():
            # Home Assistant said no, so no agent with this name is ours.
            if record.readable and record.making.pop(entry["entry_id"], None):
                record.write()

        try:
            reply = await ha.request(
                "POST", f"/api/config/config_entries/subentries/flow/{flow['flow_id']}", json=data
            )
        except Refused:
            nothing_was_made()
            raise
        if reply.get("type") != "create_entry":
            nothing_was_made()
            raise Failed(f"Could not add the conversation agent: {reply.get('errors')}")
        subentries = await ha.command(
            "config_entries/subentries/list", entry_id=entry["entry_id"]
        )
        # The one that was not there before: nothing else with the name,
        # and nothing that is not a conversation agent, can be taken for it.
        new = [
            s
            for s in subentries
            if s["subentry_id"] not in before
            and s["subentry_type"] == "conversation"
            and s["title"] == agent_name
        ]
        if not new:
            raise Failed(f"The agent '{agent_name}' was added but Home Assistant does not list it.")
        if len(new) > 1:
            # Someone made another of the same name at the same moment.
            nothing_was_made()
            raise Failed(
                f"{len(new)} new agents are named '{agent_name}', and which one this script made "
                "cannot be told. Remove the one you do not want and run setup again."
            )
        subentry = new[0]
        # Written down at once: an agent made and not recorded would be
        # left behind for ever. Over a record that could not be read, too:
        # it is replaced by one that can.
        ours.append(subentry["subentry_id"])
        record.making.pop(entry["entry_id"], None)
        removable = record.readable
        record.write()
        record.readable = removable

    entity = await registry_entity(
        ha, "conversation", "ollama", subentry_id=subentry["subentry_id"], wait=30
    )
    if not entity:
        raise Failed("The Ollama conversation agent was added but has no entity.")
    log(f"conversation agent: {entity}")
    return entity, entry["entry_id"], subentry["subentry_id"], record


async def jarvis_flow(ha, flow, url):
    """Submits the address to a Jarvis form. Returns the reply, with the form
    removed again if it was refused."""
    reply = await ha.request(
        "POST", f"/api/config/config_entries/flow/{flow['flow_id']}", json={"url": url}
    )
    if reply.get("type") == "form" and reply.get("flow_id"):
        await ha.request(
            "DELETE", f"/api/config/config_entries/flow/{reply['flow_id']}", quiet=True
        )
    return reply


async def ensure_jarvis(ha):
    """Adds the Jarvis agent, which hands what is said to the orchestrator.

    Returns its entity, or None when Home Assistant should ask Ollama itself:
    USE_ORCHESTRATOR=no, or the orchestrator is not answering. An agent that
    was added earlier is never removed; it is only left unused.
    """
    mode = setting("USE_ORCHESTRATOR").lower()
    if mode not in ("auto", "yes", "no"):
        raise Failed("USE_ORCHESTRATOR must be auto, yes or no.")
    url = setting("ORCHESTRATOR_URL") or (
        f"http://orchestrator.internal:{setting('ORCHESTRATOR_PORT')}"
    )
    start_it = (
        "Start it with: cd orchestrator && uv run jarvis-orchestrator   then run this again."
    )
    entries = await ha.request("GET", "/api/config/config_entries/entry")
    entry = next((e for e in entries if e["domain"] == "jarvis"), None)
    if mode == "no":
        if entry:
            log("the Jarvis agent is added, but USE_ORCHESTRATOR=no: it is left alone, unused")
        else:
            log("USE_ORCHESTRATOR=no: the Jarvis agent is not added")
        return None

    if entry:
        log(f"the Jarvis agent is already added; making sure it points at {url}")
        flow = await ha.request(
            "POST",
            "/api/config/config_entries/flow",
            json={"handler": "jarvis", "entry_id": entry["entry_id"]},
            missing_ok=True,
        )
        # No form at all: the entry is there but Home Assistant no longer
        # has the agent's code, as when the mount in compose.yaml is gone.
        reply = await jarvis_flow(ha, flow, url) if flow else {"reason": "the agent is not loaded"}
        if reply.get("type") == "abort" and reply.get("reason") == "reconfigure_successful":
            log("the orchestrator answers there")
        else:
            problem = reply.get("errors") or reply.get("reason") or reply.get("type")
            message = f"The orchestrator is not answering at {url} ({problem}). {start_it}"
            if mode == "yes":
                raise Failed(message)
            log(message)
            log("The Jarvis agent is kept, unused. Home Assistant will ask Ollama directly until then.")
            return None
    else:
        log(f"adding the Jarvis agent, with the orchestrator at {url}")
        flow = await ha.request(
            "POST",
            "/api/config/config_entries/flow",
            json={"handler": "jarvis", "show_advanced_options": False},
            missing_ok=True,
        )
        if flow is None:
            message = (
                "Home Assistant does not have the Jarvis agent. It is loaded from "
                "/config/custom_components/jarvis when Home Assistant starts: check that "
                "compose.yaml mounts it, then restart Home Assistant."
            )
            if mode == "yes":
                raise Failed(message)
            log(message)
            log("Home Assistant will ask Ollama directly.")
            return None
        reply = await jarvis_flow(ha, flow, url)
        if reply.get("type") != "create_entry":
            problem = reply.get("errors") or reply.get("reason") or reply.get("type")
            message = f"The orchestrator is not answering at {url} ({problem}). {start_it}"
            if mode == "yes":
                raise Failed(message)
            log(message)
            log("Home Assistant will ask Ollama directly until then.")
            return None
        log(f"added the Jarvis agent: '{reply['title']}'")

    entity = await registry_entity(ha, "conversation", "jarvis", wait=30)
    if not entity:
        raise Failed("The Jarvis agent was added but has no entity.")
    log(f"conversation agent: {entity}")
    return entity


# The name the orchestrator's token goes by in Home Assistant, under the
# account's Security tab.
TOKEN_NAME = "Jarvis orchestrator"
# That name, or that name and the time a later run made its replacement.
TOKEN_NAMES = re.compile(re.escape(TOKEN_NAME) + r"( \(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\))?")


async def ensure_tool_server(ha):
    """Adds Home Assistant's MCP server, which offers its devices as tools.

    The orchestrator uses the part of it that serves the Assist API: the
    devices exposed to Assist, and nothing that administers Home Assistant.
    """
    entries = await ha.request("GET", "/api/config/config_entries/entry")
    if any(e["domain"] == "mcp_server" for e in entries):
        log("the tool server (Model Context Protocol Server) is already added")
        return
    flow = await ha.request(
        "POST",
        "/api/config/config_entries/flow",
        json={"handler": "mcp_server", "show_advanced_options": False},
    )
    reply = await ha.request(
        "POST", f"/api/config/config_entries/flow/{flow['flow_id']}", json={}
    )
    if reply.get("type") != "create_entry":
        if reply.get("flow_id"):
            await ha.request(
                "DELETE", f"/api/config/config_entries/flow/{reply['flow_id']}", quiet=True
            )
        raise Failed(
            "Home Assistant could not add its tool server (Model Context Protocol Server): "
            f"{reply.get('errors') or reply.get('reason') or reply.get('type')}"
        )
    log(f"added the tool server: '{reply['title']}'")


async def make_tools_token(ha):
    """Makes the orchestrator a long-lived token and leaves it in a file here.

    An earlier one of the same name is removed first, so that running setup
    again replaces the token rather than collecting them. Nothing about the
    token is logged or printed.
    """
    path = setting("TOOLS_TOKEN_FILE")
    if not path:
        log("no new token for the orchestrator was asked for")
        return

    async def ours():
        return [
            token["id"]
            for token in await ha.command("auth/refresh_tokens")
            if token.get("type") == "long_lived_access_token"
            and TOKEN_NAMES.fullmatch(str(token.get("client_name", "")))
        ]

    # The new one is made and safely written before the earlier ones go, so
    # a failure part-way never leaves the orchestrator with no token at all.
    # Home Assistant wants each name once, hence the time in the new one's.
    earlier = await ours()
    name = TOKEN_NAME if not earlier else f"{TOKEN_NAME} ({time.strftime('%Y-%m-%d %H:%M:%S')})"
    token = await ha.command("auth/long_lived_access_token", client_name=name, lifespan=3650)
    part = path + ".part"
    made_part = False
    try:
        # Created for this user only, and never opened if something is there.
        # Written whole under another name first: a file at the real path is
        # always a complete token.
        handle = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        made_part = True
        with os.fdopen(handle, "w") as file:
            file.write(token + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(part, path)
    except OSError as error:
        kind = type(error).__name__
        if made_part:
            with contextlib.suppress(OSError):
                os.unlink(part)
        # Only the one this run made: it is the one with this run's name.
        for made in await ha.command("auth/refresh_tokens"):
            if made.get("client_name") == name and made["id"] not in earlier:
                await ha.command("auth/delete_refresh_token", refresh_token_id=made["id"])
        raise Failed(f"Could not write the token file ({kind}). The new token was removed.") from None
    for token_id in earlier:
        await ha.command("auth/delete_refresh_token", refresh_token_id=token_id)
        log("removed an earlier token made for the orchestrator")
    log(f"made the token '{name}' (it lasts ten years; it is listed under your")
    log("profile's Security tab, where it can be removed)")


async def place_test_lights(ha):
    """For test-stack.sh: puts demo devices in areas, so a request for "the
    light" in a room has one light to mean."""
    wanted = setting("TEST_LIGHT_AREAS")
    if not wanted:
        return
    areas = {a["name"]: a["area_id"] for a in await ha.command("config/area_registry/list")}
    registry = await ha.command("config/entity_registry/list")
    for pair in wanted.split(","):
        entity, _, area = pair.partition("=")
        if area not in areas:
            areas[area] = (await ha.command("config/area_registry/create", name=area))["area_id"]
        device = next((e["device_id"] for e in registry if e["entity_id"] == entity), None)
        if not device:
            raise Failed(f"{entity} has no device to put in '{area}'.")
        await ha.command("config/device_registry/update", device_id=device, area_id=areas[area])
        log(f"{entity} is in '{area}'")


async def remove_earlier_agents(ha, record, entry_id, current, old_entity, new_entity):
    """Removes the Ollama agents this script made for other models.

    Only agents in the script's own record are removed, whatever any agent
    is called. The one for the model in use (`current`) always stays: it is
    what the pipeline uses, or falls back to without an orchestrator.
    """
    if not record.readable:
        log("the record could not be read at the start of this run; no agent is removed")
        return
    ours = record.agents.get(entry_id, [])
    subentries = await ha.command("config_entries/subentries/list", entry_id=entry_id)
    there = {s["subentry_id"]: s for s in subentries}

    # The agent the pipeline has just moved off, if it is not ours, is named.
    if old_entity and old_entity != new_entity:
        registry = await ha.command("config/entity_registry/list")
        old = next((e for e in registry if e["entity_id"] == old_entity), None)
        if old and old.get("platform") != "jarvis":
            if old.get("config_subentry_id") not in (*ours, current):
                log(f"the pipeline's earlier agent {old_entity} is not one of ours; left alone")

    kept = []
    for agent in ours:
        if agent == current:
            kept.append(agent)
        elif agent in there:
            await ha.command(
                "config_entries/subentries/delete", entry_id=entry_id, subentry_id=agent
            )
            log(f"removed the earlier agent '{there[agent]['title']}'")
        # One that is no longer there was removed by hand; it is forgotten.
    if kept != ours:
        record.agents[entry_id] = kept
        record.write()


async def piper_voice(ha, tts_engine):
    """Returns (language, voice) for the pipeline, checked against what Piper offers."""
    voice = setting("PIPER_VOICE")
    if not voice:
        raise Failed("PIPER_VOICE is not set. It names the voice, e.g. en_GB-alan-medium.")
    language = voice.split("-")[0]  # en_GB-alan-medium -> en_GB
    offered = await ha.command("tts/engine/voices", engine_id=tts_engine, language=language)
    names = [v["voice_id"] for v in (offered or {}).get("voices") or []]
    if voice not in names:
        raise Failed(
            f"Piper does not offer the voice {voice} for {language}. "
            f"It offers: {', '.join(names) or 'none for that language'}. Fix PIPER_VOICE in .env."
        )
    return language, voice


async def ensure_pipeline(ha, conversation, stt, tts):
    name = setting("ASSISTANT_NAME")
    language = setting("ASSISTANT_LANGUAGE")
    tts_language, tts_voice = await piper_voice(ha, tts)
    wanted = {
        "name": name,
        "language": language,
        "conversation_engine": conversation,
        "conversation_language": language,
        "stt_engine": stt,
        "stt_language": setting("WHISPER_LANGUAGE"),
        "tts_engine": tts,
        "tts_language": tts_language,
        "tts_voice": tts_voice,
        "wake_word_entity": None,
        "wake_word_id": None,
        # Simple commands ("turn on the light") are handled by Home Assistant
        # itself and never reach the LLM.
        "prefer_local_intents": True,
    }
    for key, value in wanted.items():
        log(f"  {key}: {value}")

    listing = await ha.command("assist_pipeline/pipeline/list")
    existing = next((p for p in listing["pipelines"] if p["name"] == name), None)
    previous_agent = existing["conversation_engine"] if existing else None
    if existing is None:
        pipeline = await ha.command("assist_pipeline/pipeline/create", **wanted)
        log(f"voice pipeline '{name}' created")
    elif all(existing.get(key) == value for key, value in wanted.items()):
        pipeline = existing
        log(f"voice pipeline '{name}' already exists with these settings")
    else:
        pipeline = await ha.command(
            "assist_pipeline/pipeline/update", pipeline_id=existing["id"], **wanted
        )
        log(f"voice pipeline '{name}' updated")

    if listing.get("preferred_pipeline") != pipeline["id"]:
        await ha.command("assist_pipeline/pipeline/set_preferred", pipeline_id=pipeline["id"])
        log(f"'{name}' is now the preferred assistant")
    else:
        log(f"'{name}' is already the preferred assistant")
    return pipeline["id"], previous_agent


async def wait_until_ready(ha, entity):
    """Waits for an entity to be loaded. Adding or removing an agent makes Home
    Assistant reload Ollama, and for a moment its agents do not exist."""
    deadline = time.monotonic() + 60
    while True:
        state = await ha.request("GET", f"/api/states/{entity}", quiet=True, missing_ok=True)
        if state is not None and state.get("state") != "unavailable":
            log(f"{entity} is ready")
            return
        if time.monotonic() > deadline:
            raise Failed(f"{entity} did not become ready within 60s.")
        await asyncio.sleep(1)


async def run_pipeline(ha, pipeline_id, text, limit, device_id=None):
    """Sends typed text through the pipeline, as the Assist box does.

    Returns what happened: the answer, which agent handled it, whether Home
    Assistant answered it itself, and whether the answer was an error.
    """
    ha.ws_id += 1
    run_id = ha.ws_id
    started = time.monotonic()
    message = {
        "id": run_id,
        "type": "assist_pipeline/run",
        "start_stage": "intent",
        "end_stage": "intent",
        "input": {"text": text},
        "pipeline": pipeline_id,
    }
    if device_id:
        message["device_id"] = device_id
    await ha.ws.send_json(message)
    result = {"answer": None, "engine": None, "local": False, "error": False}
    progress = 0
    try:
        # One limit for the whole question. Nothing arrives while Ollama loads
        # the model, so each wait is given all the time that is left.
        async with asyncio.timeout(limit):
            while True:
                reply = await ha.receive(limit)
                if reply.get("id") != run_id:
                    continue
                if reply.get("type") == "result" and not reply.get("success"):
                    raise Failed(f"The pipeline would not start: {reply.get('error')}")
                if reply.get("type") != "event":
                    continue
                event = reply["event"]
                took = time.monotonic() - started
                if event["type"] == "intent-progress":
                    # One of these arrives per piece of the answer.
                    progress += 1
                    if progress == 1:
                        log(f"first piece of the answer at {took:.2f}s")
                    continue
                log(f"pipeline event '{event['type']}' at {took:.2f}s")
                if event["type"] == "intent-start":
                    result["engine"] = event["data"].get("engine")
                    log(f"  handled by: {result['engine']}")
                elif event["type"] == "intent-end":
                    result["local"] = bool(event["data"].get("processed_locally"))
                    response = event["data"]["intent_output"]["response"]
                    result["answer"] = response.get("speech", {}).get("plain", {}).get("speech")
                    result["error"] = response.get("response_type") == "error"
                elif event["type"] == "error":
                    raise Failed(f"The pipeline failed: {event['data']}")
                elif event["type"] == "run-end":
                    break
    except TimeoutError:
        raise Failed(
            f"No answer within {limit}s. Check that Ollama is running and can load the model."
        ) from None
    result["seconds"] = time.monotonic() - started
    return result


async def ask(ha, pipeline_id, agent, through_orchestrator):
    """Asks the test question and fails unless the LLM answered it, through
    the agent the pipeline was just given."""
    question = setting("TEST_QUESTION")
    limit = int(setting("TEST_TIMEOUT_SECONDS"))
    log(f"question: {question}")
    log(f"(the first answer waits for Ollama to load the model; limit {limit}s)")
    result = await run_pipeline(ha, pipeline_id, question, limit)
    if result["local"]:
        raise Failed(
            "Home Assistant answered the test question itself, so the LLM "
            "was not tested. Set TEST_QUESTION to something only the LLM "
            "can answer."
        )
    if result["error"]:
        hint = ""
        if through_orchestrator:
            hint = (
                " The question went to the orchestrator: check that it is running "
                "(cd orchestrator && uv run jarvis-orchestrator) and read its log."
            )
        raise Failed(f"The assistant answered with an error: {result['answer']}{hint}")
    if not result["answer"]:
        raise Failed("The pipeline finished without an answer.")
    if result["engine"] != agent:
        raise Failed(
            f"The question was handled by {result['engine']}, not by {agent}, "
            "which the pipeline was just set to use."
        )
    log(f"answer: {result['answer']}")
    log(f"answered in {result['seconds']:.2f}s")
    if through_orchestrator:
        log("the answer came through the orchestrator")
    else:
        log("the answer came from Ollama directly, not through the orchestrator")


async def check_local_first(ha, pipeline_id):
    """Home Assistant gets the first go at every sentence, and only what it
    cannot handle goes on to the agent. Says which happened; never fails the
    setup, since what Home Assistant answers itself varies by version."""
    question = setting("LOCAL_QUESTION")
    if not question:
        return
    log(f"question: {question}")
    result = await run_pipeline(ha, pipeline_id, question, int(setting("TEST_TIMEOUT_SECONDS")))
    log(f"answer: {result['answer']}")
    if result["local"] and not result["error"] and result["answer"]:
        log("Home Assistant answered that itself, before the agent: as it should")
    elif result["local"]:
        log("NOTE: Home Assistant took that itself, but answered with an error.")
    else:
        log(
            "NOTE: that went to the agent, not to Home Assistant's own commands. Check "
            "'Prefer handling commands locally' on the assistant in Settings > Voice assistants."
        )


async def check_room(ha, pipeline_id, agent):
    """For test-stack.sh: asks from a device that is in an area, so the room
    can be seen arriving in the orchestrator's log."""
    room = setting("TEST_ROOM")
    if not room:
        return
    registry = await ha.command("config/entity_registry/list")
    device_id = next((e["device_id"] for e in registry if e["entity_id"] == agent), None)
    if not device_id:
        raise Failed(f"{agent} has no device to ask from.")
    areas = await ha.command("config/area_registry/list")
    area = next((a for a in areas if a["name"] == room), None)
    if area is None:
        area = await ha.command("config/area_registry/create", name=room)
        log(f"area '{room}' created")
    await ha.command("config/device_registry/update", device_id=device_id, area_id=area["area_id"])
    log(f"asking from a device in '{room}'")
    result = await run_pipeline(
        ha, pipeline_id, setting("TEST_QUESTION"), int(setting("TEST_TIMEOUT_SECONDS")), device_id
    )
    if result["error"] or not result["answer"]:
        raise Failed(f"The question from '{room}' was not answered: {result['answer']}")
    if result["local"] or result["engine"] != agent:
        raise Failed(f"The question from '{room}' was handled by {result['engine']}, not {agent}.")
    log(f"answer from '{room}': {result['answer']}")


async def main():
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        ha = HomeAssistant(session, setting("HA_URL"))
        done = await wait_until_up(ha)
        # Everything after the first login is inside the try, so a failure
        # part-way still revokes that login.
        try:
            await sign_in(ha, done)
            await ha.connect_websocket()

            say("Core settings")
            await set_time_zone(ha)

            say("Speech: Whisper and Piper")
            stt = await ensure_wyoming(
                ha, "stt", "WHISPER_HOST", "WHISPER_CONTAINER_PORT", "Whisper"
            )
            tts = await ensure_wyoming(ha, "tts", "PIPER_HOST", "PIPER_CONTAINER_PORT", "Piper")

            say("The LLM: Ollama")
            conversation, ollama_entry, ollama_agent_id, record = await ensure_ollama(ha)

            say("Home Assistant's tools, for the orchestrator")
            if setting("USE_ORCHESTRATOR").lower() not in ("auto", "yes", "no"):
                raise Failed("USE_ORCHESTRATOR must be auto, yes or no.")
            if setting("USE_ORCHESTRATOR").lower() == "no":
                log("USE_ORCHESTRATOR=no: the tool server is not added")
            else:
                await ensure_tool_server(ha)
                await make_tools_token(ha)
                await place_test_lights(ha)

            say("The Jarvis agent and the orchestrator")
            jarvis = await ensure_jarvis(ha)
            if jarvis:
                conversation = jarvis

            say(f"Voice pipeline '{setting('ASSISTANT_NAME')}'")
            pipeline_id, previous_agent = await ensure_pipeline(ha, conversation, stt, tts)
            # The Ollama agent for this model is kept when the pipeline moves
            # to Jarvis: it is what the pipeline falls back to without an
            # orchestrator. Agents made for earlier models go.
            await remove_earlier_agents(
                ha, record, ollama_entry, ollama_agent_id, previous_agent, conversation
            )

            say("Asking a question through the pipeline")
            await wait_until_ready(ha, conversation)
            await ask(ha, pipeline_id, conversation, through_orchestrator=bool(jarvis))

            say("Checking that Home Assistant still answers simple commands itself")
            await check_local_first(ha, pipeline_id)
            if jarvis:
                await check_room(ha, pipeline_id, jarvis)
        finally:
            if ha.ws is not None:
                await ha.ws.close()
            await sign_out(ha)
    say("Home Assistant is configured")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Failed as error:
        print(f"\n[{now()}] FAILED: {error}", flush=True)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
