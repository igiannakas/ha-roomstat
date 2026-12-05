"""A small stand-in for voluptuous, for the stubbed Home Assistant of the
end-to-end tests (installed only when voluptuous itself is missing).

It keeps what the integration's forms and services use: ``Schema`` that
validates a dict (required and optional keys, defaults filled in, unknown keys
refused), ``Required`` / ``Optional`` markers with ``.schema`` and a callable
``.default`` as in voluptuous, and the validators ``All``, ``Coerce``,
``Range`` and ``In``.  Not a test module.
"""
from __future__ import annotations

import sys
import types


class Invalid(Exception):
    pass


class _Undefined:
    def __repr__(self) -> str:
        return "UNDEFINED"


UNDEFINED = _Undefined()


class Marker:
    def __init__(self, schema, msg=None, description=None):
        self.schema = schema
        self.description = description

    def __hash__(self):
        return hash(self.schema)

    def __eq__(self, other):
        return self.schema == getattr(other, "schema", other)

    def __repr__(self):
        return f"{type(self).__name__}({self.schema!r})"


class Required(Marker):
    def __init__(self, schema, msg=None, default=UNDEFINED, description=None):
        super().__init__(schema, msg, description)
        self.default = UNDEFINED if default is UNDEFINED else (lambda d=default: d)


class Optional(Marker):
    def __init__(self, schema, msg=None, default=UNDEFINED, description=None):
        super().__init__(schema, msg, description)
        self.default = UNDEFINED if default is UNDEFINED else (lambda d=default: d)


def _check(validator, value):
    if isinstance(validator, Schema):
        return validator(value)
    if isinstance(validator, dict):
        return Schema(validator)(value)
    if isinstance(validator, type):
        if validator is float and isinstance(value, int) and not isinstance(value, bool):
            return float(value)
        if not isinstance(value, validator):
            raise Invalid(f"expected {validator.__name__}")
        return value
    if callable(validator):
        return validator(value)
    if validator == value:
        return value
    raise Invalid("value not allowed")


class Schema:
    def __init__(self, schema, extra=False):
        self.schema = schema

    def __call__(self, data):
        if not isinstance(self.schema, dict):
            return _check(self.schema, data)
        if not isinstance(data, dict):
            raise Invalid("expected a dictionary")
        out = {}
        keys = {(k.schema if isinstance(k, Marker) else k): k for k in self.schema}
        for name in data:
            if name not in keys:
                raise Invalid(f"extra keys not allowed: {name}")
        for name, marker in keys.items():
            validator = self.schema[marker]
            if name in data:
                out[name] = _check(validator, data[name])
            elif isinstance(marker, Marker) and marker.default is not UNDEFINED:
                out[name] = marker.default()
            elif isinstance(marker, Required):
                raise Invalid(f"required key not provided: {name}")
        return out


def All(*validators):
    def run(value):
        for validator in validators:
            value = _check(validator, value)
        return value
    return run


def Coerce(kind):
    def run(value):
        try:
            return kind(value)
        except (TypeError, ValueError) as err:
            raise Invalid(f"expected {kind.__name__}") from err
    return run


def Range(min=None, max=None, min_included=True, max_included=True):
    def run(value):
        if min is not None and (value < min or (value == min and not min_included)):
            raise Invalid("value too small")
        if max is not None and (value > max or (value == max and not max_included)):
            raise Invalid("value too big")
        return value
    return run


def In(container):
    def run(value):
        if value not in container:
            raise Invalid("not a valid value")
        return value
    return run


def install() -> None:
    """Put the stand-in in ``sys.modules`` as ``voluptuous`` unless the real
    one is importable."""
    try:
        import voluptuous  # noqa: F401
        return
    except ImportError:
        pass
    module = types.ModuleType("voluptuous")
    module.__dict__.update(
        Schema=Schema, Required=Required, Optional=Optional, Marker=Marker, Invalid=Invalid,
        UNDEFINED=UNDEFINED, All=All, Coerce=Coerce, Range=Range, In=In,
    )
    sys.modules["voluptuous"] = module
