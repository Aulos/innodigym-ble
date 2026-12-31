"""Constants for the Innodigym custom integration."""

DOMAIN = "innodigym"
CONF_URL = "url"
DEFAULT_BRIDGE_URL = "http://192.168.2.18:8080"

# Fallback coordinator poll cadence; normal updates arrive over SSE (/api/events).
POLL_INTERVAL_S = 15.0
# Coalesce continuous force/position updates pushed to HA state machine to ~1 Hz so the
# recorder DB is not flooded, while discrete events push immediately.
COALESCE_INTERVAL_S = 1.0

MODES = ["standard", "eccentric", "chain", "speed"]
VOLUME_MIN = 0
VOLUME_MAX = 10
