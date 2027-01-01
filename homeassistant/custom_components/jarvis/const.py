"""Constants for the Jarvis integration."""

DOMAIN = "jarvis"

CONF_URL = "url"

# In the compose stack from deploy/, Home Assistant reaches the machine the
# orchestrator runs on by this name.
DEFAULT_URL = "http://orchestrator.internal:8700"

# A little longer than the orchestrator gives one request, so its own answer
# about running out of time arrives before this gives up.
REQUEST_TIMEOUT_SECONDS = 125
HEALTH_TIMEOUT_SECONDS = 10

# What the orchestrator calls itself at /healthz. Without it, whatever is at
# the address is not given what is said in the house.
SERVICE_NAME = "jarvis-orchestrator"

# The longest session id the orchestrator keeps.
MAX_SESSION_ID_CHARS = 128

# The most of an answer that is read. A reply is a sentence or two.
MAX_ANSWER_BYTES = 256 * 1024
