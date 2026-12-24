#!/usr/bin/env python
"""Conversion between driver type hints / values and JSON."""

import base64
import dataclasses
import enum
import inspect
import math
import types
import typing
from typing import Any

from .registry import Command

_UNION_TYPES = (typing.Union, types.UnionType)


def _enum_doc(cls: type[enum.Enum]) -> str:
    return ", ".join(f"{m.name}={m.value!r}" for m in cls)


def type_schema(tp) -> dict[str, Any]:
    """Return the JSON schema for type hint `tp` ({} if unknown)."""
    if tp is Any or tp is inspect.Parameter.empty or isinstance(tp, str):
        return {}
    if tp is type(None):
        return {"type": "null"}

    origin = typing.get_origin(tp)
    args = typing.get_args(tp)

    if origin in _UNION_TYPES:
        options = [type_schema(a) for a in args]
        return {"anyOf": options} if all(options) else {}
    if origin is typing.Literal:
        return {"enum": list(args)}
    if origin in (list, set, frozenset):
        return {"type": "array", "items": type_schema(args[0]) if args else {}}
    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            return {"type": "array", "items": type_schema(args[0])}
        return {
            "type": "array",
            "prefixItems": [type_schema(a) for a in args],
            "minItems": len(args),
            "maxItems": len(args),
        }
    if origin is dict:
        value = type_schema(args[1]) if len(args) == 2 else {}
        return {"type": "object", "additionalProperties": value}
    if origin is not None:
        return {}

    if inspect.isclass(tp):
        if issubclass(tp, enum.Flag):
            return {
                "type": "array",
                "items": {"enum": [m.name for m in tp]},
                "description": f"{tp.__name__} flags: {_enum_doc(tp)}",
            }
        if issubclass(tp, enum.Enum):
            return {
                "enum": [m.name for m in tp],
                "description": f"{tp.__name__}: {_enum_doc(tp)}",
            }
        if tp is bool:
            return {"type": "boolean"}
        if tp is int:
            return {"type": "integer"}
        if tp is float:
            return {"type": "number"}
        if tp is str:
            return {"type": "string"}
        if tp in (bytes, bytearray):
            return {
                "type": "string",
                "contentEncoding": "base64",
                "description": "base64 encoded bytes",
            }
        if dataclasses.is_dataclass(tp):
            return _dataclass_schema(tp)
    return {}


def _field_hints(cls) -> dict[str, Any]:
    try:
        return typing.get_type_hints(cls)
    except Exception:
        return {f.name: f.type for f in dataclasses.fields(cls)}


def _dataclass_schema(cls) -> dict[str, Any]:
    hints = _field_hints(cls)
    properties, required = {}, []
    for f in dataclasses.fields(cls):
        properties[f.name] = type_schema(hints.get(f.name, Any))
        if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
            required.append(f.name)
    schema = {"type": "object", "title": cls.__name__, "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _default(value) -> tuple[bool, Any]:
    """Return (representable, json value) for a parameter default."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return True, value
    if isinstance(value, enum.Enum):
        return True, to_json(value)
    return False, None


def command_schema(command: Command) -> dict[str, Any]:
    """Return the JSON schema of the arguments of `command`."""
    properties, required = {}, []
    for p in command.parameters():
        schema = type_schema(command.hints.get(p.name, Any))
        if p.default is p.empty:
            required.append(p.name)
        else:
            ok, value = _default(p.default)
            if ok:
                schema = {**schema, "default": value}
        properties[p.name] = schema
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def return_schema(command: Command) -> dict[str, Any]:
    return type_schema(command.hints.get("return", Any))


# JSON -> python


def _enum_member(cls: type[enum.Enum], value):
    if isinstance(value, cls):
        return value
    if isinstance(value, str):
        if value in cls.__members__:
            return cls[value]
        for member in cls:
            if member.name.lower() == value.lower():
                return member
    for member in cls:
        if member.value == value:
            return member
    raise ValueError(f"{value!r} is not one of {[m.name for m in cls]}")


def _flag(cls: type[enum.Flag], value):
    if isinstance(value, int) and not isinstance(value, bool):
        return cls(value)
    if isinstance(value, str):
        value = [v.strip() for v in value.split("|") if v.strip()]
    if isinstance(value, list):
        result = cls(0)
        for v in value:
            result |= _enum_member(cls, v)
        return result
    raise ValueError(f"{value!r} is not a valid {cls.__name__}")


def from_json(tp, value):
    """Convert JSON `value` to an instance of type hint `tp`."""
    if tp is Any or tp is inspect.Parameter.empty or isinstance(tp, str):
        return value

    origin = typing.get_origin(tp)
    args = typing.get_args(tp)

    if origin in _UNION_TYPES:
        if value is None and type(None) in args:
            return None
        errors = []
        for arg in args:
            if arg is type(None):
                continue
            try:
                return from_json(arg, value)
            except (ValueError, TypeError) as e:
                errors.append(str(e))
        raise ValueError("; ".join(errors))
    if origin is typing.Literal:
        if value not in args:
            raise ValueError(f"{value!r} is not one of {list(args)}")
        return value
    if origin in (list, set, frozenset, tuple):
        if not isinstance(value, list):
            raise ValueError(f"expected a list, got {value!r}")
        if origin is tuple and not (len(args) == 2 and args[1] is Ellipsis):
            if args and len(args) != len(value):
                raise ValueError(f"expected {len(args)} items, got {len(value)}")
            return tuple(from_json(a, v) for a, v in zip(args, value))
        item = args[0] if args else Any
        return origin(from_json(item, v) for v in value)
    if origin is dict:
        if not isinstance(value, dict):
            raise ValueError(f"expected an object, got {value!r}")
        key, item = args if len(args) == 2 else (Any, Any)
        return {from_json(key, k): from_json(item, v) for k, v in value.items()}
    if origin is not None:
        return value

    if inspect.isclass(tp):
        if issubclass(tp, enum.Flag):
            return _flag(tp, value)
        if issubclass(tp, enum.Enum):
            return _enum_member(tp, value)
        if tp is bool:
            if isinstance(value, bool):
                return value
            raise ValueError(f"expected a boolean, got {value!r}")
        if tp is int:
            if isinstance(value, bool):
                raise ValueError(f"expected an integer, got {value!r}")
            if isinstance(value, int):
                return value
            if isinstance(value, float) and value.is_integer():
                return int(value)
            raise ValueError(f"expected an integer, got {value!r}")
        if tp is float:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
            raise ValueError(f"expected a number, got {value!r}")
        if tp is str:
            if isinstance(value, str):
                return value
            raise ValueError(f"expected a string, got {value!r}")
        if tp in (bytes, bytearray):
            try:
                return tp(base64.b64decode(value, validate=True))
            except (ValueError, TypeError) as e:
                raise ValueError(f"expected a base64 encoded string ({e})") from None
        if dataclasses.is_dataclass(tp):
            return _dataclass(tp, value)
    return value


def _dataclass(cls, value):
    if not isinstance(value, dict):
        raise ValueError(f"expected an object for {cls.__name__}, got {value!r}")
    hints = _field_hints(cls)
    schema = _dataclass_schema(cls)
    names = list(schema["properties"])
    unknown = set(value) - set(names)
    if unknown:
        raise ValueError(
            f"{cls.__name__} has no fields {sorted(unknown)}, valid: {names}"
        )
    missing = [name for name in schema.get("required", []) if name not in value]
    if missing:
        raise ValueError(
            f"{cls.__name__} is missing required fields {missing}, valid: {names}"
        )
    return cls(**{k: from_json(hints.get(k, Any), v) for k, v in value.items()})


def bind_arguments(command: Command, args: dict[str, Any]) -> dict[str, Any]:
    """Validate and convert JSON `args` into keyword arguments for `command`."""
    params = {p.name: p for p in command.parameters()}
    unknown = set(args) - set(params)
    if unknown:
        raise ValueError(
            f"{command.name}() has no parameters {sorted(unknown)}, "
            f"valid: {list(params)}"
        )
    missing = [
        name for name, p in params.items() if p.default is p.empty and name not in args
    ]
    if missing:
        raise ValueError(f"{command.name}() is missing required parameters {missing}")

    kwargs = {}
    for name, value in args.items():
        try:
            kwargs[name] = from_json(command.hints.get(name, Any), value)
        except (ValueError, TypeError) as e:
            raise ValueError(f"parameter {name!r}: {e}") from None
    return kwargs


# python -> JSON


def to_json(value):
    """Convert a driver return value into JSON compatible data."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, enum.Flag):
        return [m.name for m in value]
    if isinstance(value, enum.Enum):
        return value.name
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, (bytes, bytearray)):
        return {
            "encoding": "base64",
            "length": len(value),
            "data": base64.b64encode(value).decode("ascii"),
        }
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: to_json(getattr(value, f.name)) for f in dataclasses.fields(value)
        }
    if isinstance(value, dict):
        return {str(to_json(k)): to_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_json(v) for v in value]
    return repr(value)
