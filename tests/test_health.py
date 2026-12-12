"""Apple Health's setting (health.py): off unless the profile says on; the tools are hidden while it is off."""

from __future__ import annotations

import unittest

try:
    from .support import PluginTest
except ImportError:
    from support import PluginTest  # type: ignore[no-redef]

SETTING = "plugins.entries.hervi.settings.health"


def config(**values):
    return {"plugins": {"entries": {"hervi": {"settings": values}}}}


class SwitchTests(PluginTest):
    def test_health_is_off_unless_the_setting_says_on(self):
        health = self.plugin.health
        self.assertEqual(health.switch({}), (False, f"{SETTING} isn't set (off by default)"))
        for value in ("on", True, 1, "true", " Yes "):
            with self.subTest(value=value):
                self.assertEqual(health.switch(config(health=value)), (True, f"{SETTING} is on"))
        for value in (False, None, 0, "off", ""):
            with self.subTest(value=value):
                self.assertEqual(health.switch(config(health=value)), (False, f"{SETTING} is off"))
        self.assertEqual(health.switch(config(health="maybe")),
                         (False, f"{SETTING} isn't true or false, so Apple Health is off"))
        self.assertFalse(health.switch(config(health=2))[0])

    def test_the_push_setting_does_not_turn_health_on(self):
        self.assertFalse(self.plugin.health.switch(config(push=True))[0])
        self.assertFalse(self.plugin.push.switch(config(health=True))[0])


class ToolsAvailableTests(PluginTest):
    def test_health_tools_are_hidden_while_the_setting_is_off(self):
        health = self.plugin.health
        self.hermes.config = config(push=True)
        self.assertFalse(health.tools_available())
        self.hermes.config = config(health=True)
        self.assertTrue(health.tools_available())

    def test_health_tools_are_registered_hidden_by_their_check(self):
        ctx = self.register()
        health_tools = [name for name in ctx.tools if name.startswith("hervi_health_")]
        self.assertEqual(len(health_tools), 13)
        self.assertEqual([ctx.tools[name]["check_fn"]() for name in health_tools], [False] * 13)
        self.assertTrue(ctx.tools["hervi_location_get"]["check_fn"]())
        self.hermes.config = config(health=True)
        self.assertEqual([ctx.tools[name]["check_fn"]() for name in health_tools], [True] * 13)


class OutsideTheDashboardTests(PluginTest):
    dashboard = False

    def test_health_tools_are_never_offered_outside_the_dashboard(self):
        self.hermes.config = config(health=True)
        self.assertFalse(self.plugin.health.tools_available())


if __name__ == "__main__":
    unittest.main()
