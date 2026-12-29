#!/usr/bin/env python
"""Discovery of SCPI driver classes and their public methods."""

import enum
import importlib
import inspect
import logging
import pkgutil
import typing
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from typing import Any, Callable

import SCPI
from SCPI import SCPI as SCPIBase

logger = logging.getLogger(__name__)

# Raw SCPI access has its own tools, which respect `allow_raw`
RAW = {"scpi_query", "scpi_query_binary", "scpi_write"}
# Class constants not shown by describe_instruments
CONSTANTS_HIDDEN = {"ERRORS", "UNSUPPORTED"}


@dataclass(frozen=True)
class Command:
    name: str
    function: Callable
    signature: inspect.Signature
    hints: dict[str, Any]
    doc: str

    @property
    def summary(self) -> str:
        return self.doc.split("\n\n", 1)[0].replace("\n", " ") if self.doc else ""

    def parameters(self) -> list[inspect.Parameter]:
        return [
            p
            for name, p in self.signature.parameters.items()
            if name != "self"
            and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
        ]


def import_drivers(extra_modules: list[str] = ()) -> list[str]:
    """Import all driver modules of the SCPI package and `extra_modules`.

    Returns the names of modules that failed to import.
    """
    names = [
        f"SCPI.{m.name}"
        for m in pkgutil.iter_modules(SCPI.__path__)
        if m.name != "device"
    ]
    failed = []
    for name in [*names, *extra_modules]:
        try:
            importlib.import_module(name)
        except Exception as e:
            logger.warning("skipping driver module %s: %s", name, e)
            failed.append(name)
    return failed


def driver_classes() -> dict[str, type]:
    """Return all imported SCPI subclasses by class name."""
    classes = {}
    todo = list(SCPIBase.__subclasses__())
    while todo:
        cls = todo.pop()
        todo.extend(cls.__subclasses__())
        other = classes.setdefault(cls.__name__, cls)
        if other is not cls:
            logger.warning(
                "duplicate driver class name %s (%s and %s)",
                cls.__name__,
                other.__module__,
                cls.__module__,
            )
    return classes


def driver_doc(cls: type) -> str:
    """Return the docstring of driver class `cls` or an inherited one.

    The generic docstring of the SCPI base class is left out.
    """
    for klass in cls.__mro__:
        if klass is SCPIBase:
            break
        doc = klass.__dict__.get("__doc__")
        if doc:
            return inspect.cleandoc(doc)
    return ""


def driver_constants(cls: type) -> dict[str, Any]:
    """Return the upper case class attributes of driver class `cls`, e.g. the
    `RANGES` and `UNITS` tables docstrings refer to.

    The generic `ERRORS` table and `UNSUPPORTED` (already hidden commands) are
    left out, sets become lists in definition order.
    """
    result = {}
    for name in sorted(dir(cls)):
        if not name.isupper() or name.startswith("_") or name in CONSTANTS_HIDDEN:
            continue
        value = getattr(cls, name)
        if callable(value):
            continue
        if isinstance(value, (set, frozenset)):
            value = sorted(value, key=_definition_order)
        result[name] = value
    return result


def _definition_order(value) -> Any:
    if isinstance(value, enum.Enum):
        return (0, value._sort_order_)
    return (1, repr(value))


def _type_hints(function: Callable) -> dict[str, Any]:
    try:
        return typing.get_type_hints(function)
    except Exception as e:
        logger.warning("unresolved type hints for %s: %s", function.__qualname__, e)
        return {}


@cache
def commands(cls: type) -> dict[str, Command]:
    """Return the public methods `cls` supports by name."""
    result = {}
    for name in sorted(dir(cls)):
        if name.startswith("_") or name in RAW or name in cls.UNSUPPORTED:
            continue
        function = getattr(cls, name)
        if not inspect.isfunction(function):
            continue
        hints = _type_hints(function)
        if typing.get_origin(hints.get("return")) is Iterator:
            continue  # only usable from python
        result[name] = Command(
            name=name,
            function=function,
            signature=inspect.signature(function),
            hints=hints,
            doc=inspect.getdoc(function) or "",
        )
    return result
