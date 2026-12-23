"""Bind verified fixture paths for one pytest item. No imports from the project."""

from __future__ import annotations

import inspect
from functools import partial, wraps
from types import GetSetDescriptorType, MethodType
from weakref import WeakKeyDictionary

import pytest

from .export import identifier

# Who put a stand-in where, and what was there before. Not kept on the function,
# because functools.wraps would copy it to a wrapper of the host.
_PLACED = WeakKeyDictionary()


class WiringError(Exception):
    """Only configuration positions and fixed codes cross the host boundary."""

    def __init__(self, reason, location, segment=0):
        self.reason = reason
        self.location = location
        self.segment = segment

    def diagnostic(self, node):
        return f"wiring_{self.reason}.{node}.{self.location}.{self.segment}"


def _fixture(get, spec, where):
    try:
        return get(spec["fixture"])
    except pytest.FixtureLookupError:
        raise WiringError("fixture", where) from None


def _storage(obj):
    # Avoid properties masquerading as __dict__ and custom lookup hooks.
    if not isinstance(inspect.getattr_static(type(obj), "__dict__", None), GetSetDescriptorType):
        raise TypeError("No ordinary attribute storage")
    return object.__getattribute__(obj, "__dict__")


def _walk(obj, parts, where):
    for i, part in enumerate(parts):
        try:
            if type(obj) is dict:
                obj = obj[part]
            else:
                value = inspect.getattr_static(obj, part)
                if _storage(obj)[part] is not value:
                    raise AttributeError(part)
                obj = value
        except (AttributeError, KeyError, TypeError):
            raise WiringError("path", where, i) from None
    return obj


def _identity(obj, parts, where):
    value = _walk(obj, parts, where)
    try:
        return identifier(value)
    except ValueError:
        raise WiringError("path", where, max(0, len(parts) - 1)) from None


def _method(owner, attr, where):
    try:
        raw = inspect.getattr_static(owner, attr)
        storage = _storage(owner)
    except (AttributeError, TypeError):
        raise WiringError("target", where) from None
    if inspect.getattr_static(type(owner), "__getattribute__") is not object.__getattribute__:
        raise WiringError("target", where)
    func = raw.__func__ if type(raw) is MethodType else raw
    if inspect.getattr_static(func, "__wrapped__", None) is not None:
        raise WiringError("wrapped", where)
    if attr in storage:
        if not isinstance(raw, MethodType) or raw.__self__ is not owner:
            raise WiringError("target", where)
        method = raw
    elif inspect.isfunction(raw):
        method = MethodType(raw, owner)
    else:
        raise WiringError("target", where)
    if (
        inspect.iscoroutinefunction(method)
        or inspect.isgeneratorfunction(method)
        or inspect.isasyncgenfunction(method)
    ):
        raise WiringError("target", where)
    return method, storage


def _wrap(session, method, name, spec, actor, where, report):
    try:
        signature = inspect.signature(method, follow_wrapped=False)
    except (ValueError, TypeError):
        raise WiringError("arguments", where) from None
    resource = spec["resource_arg"]
    caller = spec.get("actor_arg")
    for arg in (resource, caller):
        if arg and (
            arg not in signature.parameters
            or signature.parameters[arg].kind
            in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
        ):
            raise WiringError("arguments", where)

    def context(*args, **kwargs):
        try:
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            values = bound.arguments
            return {
                "actor": identifier(values[caller]) if caller else actor,
                "resource": identifier(values[resource]),
            }
        except (TypeError, ValueError):
            report(WiringError("arguments", where))
            raise

    def key(result):
        try:
            return _identity(result, spec["result_key"].split("."), where)
        except WiringError as error:
            report(WiringError("result", where, error.segment))
            raise

    return session.observe_tool(
        method, name=name, context=context, key=key if "result_key" in spec else None
    )


def install(get, session, wiring, undo, report, observers=None):
    intent = wiring["intent"]
    values = {}
    for field in ("actor", "resource", "request"):
        spec = intent[field]
        obj = _fixture(get, spec, field)
        values[field] = _identity(obj, spec["path"].split(".") if "path" in spec else [], field)
    try:
        session.name({intent[field]["name"]: values[field] for field in ("actor", "resource")})
        session.intent(**values)
    except (TypeError, ValueError):
        raise WiringError("intent", "intent") from None
    for index, (name, spec) in enumerate(wiring["methods"].items()):
        where = f"m{index}"
        obj = _fixture(get, spec, where)
        *parts, attr = spec["patch"].split(".")
        owner = _walk(obj, parts, where)
        method, storage = _method(owner, attr, where)
        wrapper = _wrap(session, method, name, spec, values["actor"], where, report)
        # Only restore a pre-existing instance attribute when one actually existed.
        # Restoring a bound method with setattr would shadow future class changes.
        if attr in storage:
            undo.callback(storage.__setitem__, attr, storage[attr])
        else:
            undo.callback(storage.pop, attr, None)
        try:
            setattr(owner, attr, wrapper)
        except Exception:
            # A host may raise its own validation exception, even after partial mutation.
            raise WiringError("target", where) from None
        if storage.get(attr) is not wrapper or inspect.getattr_static(owner, attr) is not wrapper:
            raise WiringError("target", where)
        if observers is not None:
            observers[id(storage), attr] = wrapper
            undo.callback(observers.pop, (id(storage), attr), None)


def watch(fixture, app, wiring, undo, early, observers):
    """Stand in for the declared methods until capture opens, and report earlier calls.

    An agent or client may keep the stand-in for longer than one test. It always
    forwards to the capture that is open at that moment.
    """
    for name, spec in wiring["methods"].items():
        if spec["fixture"] != fixture:
            continue
        *parts, attr = spec["patch"].split(".")
        try:
            owner = _walk(app, parts, name)
            _drop_stale(owner, attr, undo)
            method, storage = _method(owner, attr, name)
        except (WiringError, AttributeError, TypeError):
            continue  # install() reports the same problem once capture opens.
        stand_in = _stand_in(method, attr, partial(early, name), observers)
        _PLACED[stand_in.__func__] = undo, id(storage), storage.get(attr)
        storage[attr] = stand_in
        undo.callback(_restore, storage, attr, stand_in)


def missed(get, wiring, writes, undo):
    """Find write methods that had no stand-in for part of the setup.

    The app may build or replace its tools after its fixture has returned.
    Calls made since then went unseen, so nobody can rule out an early write.
    """
    for index, (name, spec) in enumerate(wiring["methods"].items()):
        if name not in writes:
            continue
        where = f"m{index}"
        *parts, attr = spec["patch"].split(".")
        try:
            owner = _walk(_fixture(get, spec, where), parts, where)
            if not _in_place(owner, attr, undo):
                _method(owner, attr, where)
                yield WiringError("early", where)
        except (WiringError, AttributeError, TypeError):
            continue  # install() reports what is wrong with the method itself.


def _stand_in(method, attr, early, observers):
    # A bound method, because deepcopy and pickle bind it to the copied app.
    @wraps(method.__func__)
    def call(self, *args, **kwargs):
        observer = observers.get((id(_storage(self)), attr))
        if observer is not None:
            return observer(*args, **kwargs)
        early()
        return method.__func__(self, *args, **kwargs)

    return MethodType(call, method.__self__)


def _restore(storage, attr, stand_in):
    # The host may have replaced the method again. That version stays.
    if storage.get(attr) is stand_in:
        previous = _PLACED[stand_in.__func__][2]
        if previous is None:
            del storage[attr]
        else:
            storage[attr] = previous


def _drop_stale(owner, attr, undo):
    """Remove a stand-in that came with a copy of the app, or back with monkeypatch."""
    storage = _storage(owner)
    if _placed(storage.get(attr)) and not _in_place(owner, attr, undo):
        _restore(storage, attr, storage[attr])


def _in_place(owner, attr, undo):
    storage = _storage(owner)
    return _placed(storage.get(attr))[:2] == (undo, id(storage))


def _placed(found):
    if type(found) is MethodType and inspect.isfunction(found.__func__):
        return _PLACED.get(found.__func__, ())
    return ()
