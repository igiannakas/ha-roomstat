"""Stubs and helpers for the hot water entry's end-to-end tests.

Not a test module.  ``tests/ha_harness.py`` installs the stub Home Assistant
the room tests run on; this module adds what the hot water entry needs on top
(the config flow base classes and selectors, a Store, the water heater and
button entities, the persistent notification), always through
``monkeypatch`` or as additions to the stub modules, so a room test that runs
after one of these sees what it saw before.
"""
from __future__ import annotations

import importlib.util
import sys
import types

from tests.ha_harness import _ROOT


class AbortFlow(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------------------
# The config flow
# ---------------------------------------------------------------------------


class _Selector:
    """A selector: remembers its config and passes a value through."""

    def __init__(self, config=None):
        self.config = config

    def __call__(self, value):
        return value


def _config(**kw):
    return types.SimpleNamespace(**kw)


class _Section:
    def __init__(self, schema, options=None):
        self.schema = schema
        self.options = options or {}


class _FlowBase:
    hass = None

    def async_show_form(self, *, step_id, data_schema=None, errors=None,
                        description_placeholders=None):
        return {"type": "form", "step_id": step_id, "data_schema": data_schema,
                "errors": errors or {}}

    def async_show_menu(self, *, step_id, menu_options):
        return {"type": "menu", "step_id": step_id, "menu_options": list(menu_options)}

    def async_create_entry(self, *, title="", data=None, **kw):
        result = {"type": "create_entry", "title": title, "data": data}
        result.update(kw)
        return result

    def async_abort(self, *, reason):
        return {"type": "abort", "reason": reason}

    def add_suggested_values_to_schema(self, schema, suggested):
        """The schema with ``suggested_value`` on each key that has one (as
        Home Assistant does)."""
        import voluptuous as vol

        out = {}
        for marker, validator in schema.schema.items():
            name = marker.schema
            if name in suggested and suggested[name] is not None:
                marker = type(marker)(name, description={"suggested_value": suggested[name]})
            out[marker] = validator
        return vol.Schema(out)


class _ConfigFlow(_FlowBase):
    unique_ids: list[str] = []

    def __init_subclass__(cls, domain=None, **kwargs):
        super().__init_subclass__(**kwargs)

    def __init__(self):
        self.unique_id = None
        self.current_entries: list = []
        self.configured_unique_ids: list[str] = []

    async def async_set_unique_id(self, unique_id):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        if self.unique_id in self.configured_unique_ids:
            raise AbortFlow("already_configured")

    def _async_current_entries(self):
        return list(self.current_entries)


class _OptionsFlow(_FlowBase):
    config_entry = None


def load_flow_modules(monkeypatch):
    """``roomstat_e2e.hotwater_flow`` and ``roomstat_e2e.config_flow`` on the
    stub flow base classes (removed again after the test)."""
    from tests.test_repairs import _install_stubs

    _install_stubs()
    selector = sys.modules["homeassistant.helpers.selector"]
    for name in ("EntitySelector", "NumberSelector", "SelectSelector", "BooleanSelector",
                 "TimeSelector"):
        monkeypatch.setattr(selector, name, _Selector, raising=False)
    for name in ("EntitySelectorConfig", "NumberSelectorConfig", "SelectSelectorConfig"):
        monkeypatch.setattr(selector, name, _config, raising=False)
    monkeypatch.setattr(selector, "NumberSelectorMode",
                        types.SimpleNamespace(BOX="box"), raising=False)
    monkeypatch.setattr(selector, "SelectSelectorMode",
                        types.SimpleNamespace(DROPDOWN="dropdown"), raising=False)
    helpers = sys.modules["homeassistant.helpers"]
    monkeypatch.setattr(helpers, "selector", selector, raising=False)
    entries = sys.modules["homeassistant.config_entries"]
    monkeypatch.setattr(entries, "ConfigFlow", _ConfigFlow, raising=False)
    monkeypatch.setattr(entries, "OptionsFlow", _OptionsFlow, raising=False)
    monkeypatch.setattr(entries, "ConfigEntry", object, raising=False)
    monkeypatch.setitem(sys.modules, "homeassistant.data_entry_flow",
                        types.SimpleNamespace(section=_Section))
    for name in ("hotwater_flow", "config_flow"):
        full = f"roomstat_e2e.{name}"
        monkeypatch.delitem(sys.modules, full, raising=False)
        spec = importlib.util.spec_from_file_location(full, _ROOT / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, full, module)
        spec.loader.exec_module(module)
    return sys.modules["roomstat_e2e.hotwater_flow"], sys.modules["roomstat_e2e.config_flow"]
