"""Tests for the Gut Check integration."""

import importlib
import importlib.util
import sys

# The baseline CI job tests Home Assistant 2026.9.0, which only the harness's old
# package covers. Alias it so the tests can import one name.
if importlib.util.find_spec("pytest_homeassistant") is None:
    for _module in ("", ".common", ".typing", ".test_util.aiohttp", ".components.diagnostics", ".components.recorder.common"):
        sys.modules[f"pytest_homeassistant{_module}"] = importlib.import_module(f"pytest_homeassistant_custom_component{_module}")
