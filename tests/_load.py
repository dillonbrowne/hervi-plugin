"""Imports plugin/ the way Hermes's plugin loader does (`hermes_cli/plugins_loader.py::_load_directory_module`):
as the package `hermes_plugins.<slug>` from its folder, under a synthetic `hermes_plugins` namespace package, after
evicting any earlier copy and its submodules.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
REPO = PLUGIN.parent
PARENT = "hermes_plugins"
NAME = f"{PARENT}.hervi"


def evict(name: str = NAME) -> None:
    for key in [key for key in sys.modules if key == name or key.startswith(name + ".")]:
        del sys.modules[key]


def load_plugin(name: str = NAME, folder: Path = PLUGIN) -> types.ModuleType:
    """A fresh import of the plugin as `name` (a second `name` stands for a second profile home)."""
    if PARENT not in sys.modules:
        namespace = types.ModuleType(PARENT)
        namespace.__path__ = []  # type: ignore[attr-defined]
        namespace.__package__ = PARENT
        sys.modules[PARENT] = namespace
    evict(name)
    spec = importlib.util.spec_from_file_location(name, folder / "__init__.py",
                                                  submodule_search_locations=[str(folder)])
    module = importlib.util.module_from_spec(spec)
    module.__package__ = name
    module.__path__ = [str(folder)]  # type: ignore[attr-defined]
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        evict(name)
        raise
    return module
