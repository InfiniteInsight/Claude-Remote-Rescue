"""The ports module must be self-consistent: every annotation resolves.

``crr/core/ports.py`` uses ``from __future__ import annotations``, so a name
that is used in a signature but never imported is invisible at import time
and only surfaces when something asks for the hints (``typing.get_type_hints``,
a runtime checker, a doc tool). ``ExitLog.last_exits`` named ``Mapping``
without importing it — pyflakes F821 — and nothing failed.
"""

import inspect
import typing

from crr.core import ports


def _protocol_methods():
    for cls_name, cls in inspect.getmembers(ports, inspect.isclass):
        if cls.__module__ != ports.__name__ or not getattr(cls, "_is_protocol", False):
            continue
        for fn_name, fn in inspect.getmembers(cls, inspect.isfunction):
            if fn.__module__ == ports.__name__:
                yield f"{cls_name}.{fn_name}", fn


def test_there_are_protocol_methods_to_check():
    # Guard the guard: an empty walk would pass the test below vacuously.
    assert any(name == "ExitLog.last_exits" for name, _fn in _protocol_methods())


def test_every_port_method_annotation_resolves():
    unresolved = []
    for name, fn in _protocol_methods():
        try:
            typing.get_type_hints(fn)
        except NameError as exc:
            unresolved.append(f"{name}: {exc}")
    assert unresolved == []
