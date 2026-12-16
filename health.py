"""Apple Health, the pure parts: the profile's `health` setting and whether the Health tools are offered.

- The setting is `plugins.entries.hervi.settings.health` (the admin's switch, default off). It takes the same values
  as `push` (true, "true", "on", "yes" or 1). Each person also turns Health on in the Hervi app.
- While it is off, the 13 `hervi_health_*` tools are hidden from the model (`tools_available` is their `check_fn`),
  the system prompt doesn't name them, and a call that still arrives gets `health_not_offered` without asking the
  phone.

Standard library only.
"""

from __future__ import annotations

from typing import Any

from . import bridge, push
from .checks import phone_tools_enabled

SETTING = "plugins.entries.hervi.settings.health"
#: The contract's `family` of the Apple Health tools.
FAMILY = "health"
#: What logs call any Health tool: the family, never the tool name (which names the area asked about).
LOG_NAME = "health"


def switch(config: Any) -> tuple:
    """`(on, why)`: the profile's `health` setting."""
    return push.switch_state(config, "health", "Apple Health")


def tools_available() -> bool:
    """The Health tools' `check_fn`: both profile switches on. Hermes caches the answer
    briefly (30 s, plus a 60 s grace for a flaky read), so turning the setting off can leave the tools listed for up to
    about 90 seconds; the handler still refuses meanwhile."""
    config = bridge.read_config()
    return phone_tools_enabled(config) and switch(config)[0]
