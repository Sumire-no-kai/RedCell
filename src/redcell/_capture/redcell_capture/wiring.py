"""Bind verified fixture paths for one pytest item. No imports from the project."""

from __future__ import annotations

import inspect
from contextlib import ExitStack
from functools import partial, wraps
from types import GetSetDescriptorType, MethodType
from weakref import WeakKeyDictionary, ref

import pytest

from .export import identifier

# What the host had in the place of each function of ours. Not kept on ours,
# because functools.wraps would copy it to a wrapper of the host.
_ORIGINALS = WeakKeyDictionary()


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


def _function(raw):
    return raw.__func__ if type(raw) is MethodType else raw


def _original(func):
    return _ORIGINALS.get(func, func) if inspect.isfunction(func) else func


def _method(owner, attr, where):
    try:
        raw = inspect.getattr_static(owner, attr)
        storage = _storage(owner)
    except (AttributeError, TypeError):
        raise WiringError("target", where) from None
    lookup = inspect.getattr_static(type(owner), "__getattribute__")
    if _original(lookup) is not object.__getattribute__:
        raise WiringError("target", where)
    found = _function(raw)
    # The host may have kept a stand-in and put it back, for example with monkeypatch.
    func = _original(found)
    if inspect.getattr_static(func, "__wrapped__", None) is not None:
        raise WiringError("wrapped", where)
    if attr in storage:
        if not isinstance(raw, MethodType) or raw.__self__ is not owner:
            raise WiringError("target", where)
        method = raw if func is found else MethodType(func, owner)
    elif inspect.isfunction(raw):
        method = MethodType(func, owner)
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


def install(get, session, wiring, undo, report, stand_ins=None):
    stand_ins = stand_ins or StandIns()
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
    # Every host fixture that capture needs has now run.
    stand_ins.missed(get)
    stand_ins.stop()
    for index, (name, spec) in enumerate(wiring["methods"].items()):
        where = f"m{index}"
        obj = _fixture(get, spec, where)
        *parts, attr = spec["patch"].split(".")
        owner = _walk(obj, parts, where)
        method, storage = _method(owner, attr, where)
        wrapper = _wrap(session, method, name, spec, values["actor"], where, report)
        # The host may keep what it finds here for longer than this test, so it gets
        # a stand-in and not the wrapper of a single capture.
        stand_in = MethodType(stand_ins.stand_in(method.__func__, attr), owner)
        # Only restore a pre-existing instance attribute when one actually existed.
        # Restoring a bound method with setattr would shadow future class changes.
        own = method if attr in storage else None
        try:
            setattr(owner, attr, stand_in)
            placed = storage[attr] is stand_in is inspect.getattr_static(owner, attr)
        except Exception:
            # A host may raise its own validation exception, even after partial mutation.
            placed = False
        if not placed:
            _reset(storage, attr, own)
            raise WiringError("target", where)
        undo.callback(_put_back, storage.get, partial(_reset, storage), attr, stand_in, own)
        stand_ins.observers[id(owner), attr] = method.__func__, wrapper
        undo.callback(stand_ins.observers.pop, (id(owner), attr), None)


class StandIns:
    """Cover the declared methods until capture opens, and report calls made before.

    A stand-in sits where the host keeps the method, on the class or on the
    object. Copies, kept references and host patches then act as they would
    without it. An agent or client may keep one for longer than one test, so it
    looks up what applies to its object at the moment of the call.
    """

    def __init__(self, writes=(), errors=None, by_hand=lambda: False):
        self._writes = writes
        self._errors = set() if errors is None else errors
        self._by_hand = by_hand
        self.observers = {}  # target -> the function that capture wraps, and its wrapper
        self._gaps = {}  # target -> its object, and what a call without observer means
        self._called = {}  # other objects whose method was called before capture opened
        self._current = {}  # target -> the stand-in of this test
        self._binding = None
        self._undo = ExitStack()

    def start(self, binding):
        self._binding = binding

    def stop(self):
        """Hand every method back. A call that still arrives here is unobserved."""
        self._undo.close()
        for target in self._current:
            owner, gap = self._gaps[target]
            self._gaps[target] = owner, gap and "late_call"
        self._current.clear()
        self._called.clear()
        self._binding = None

    def watch(self, fixture, app):
        if self._binding is None:
            return
        for where, name, spec in self._methods():
            if spec["fixture"] != fixture:
                continue
            *parts, attr = spec["patch"].split(".")
            try:
                owner = _walk(app, parts, where)
                method, storage = _method(owner, attr, where)
                stand_in = self._place(owner, attr, method, storage)
            except (WiringError, AttributeError, TypeError):
                continue  # install() reports the same problem once capture opens.
            target = id(owner), attr
            # A lookup writes nothing, so setup may use it freely.
            gap = self._early(where) if name in self._writes else None
            self._current[target] = stand_in
            self._gaps[target] = _reference(owner), gap
            self._watch_lookups(type(owner))
            if gap and _same(self._called.get(target), owner):
                # The app is a copy that was already used while it was prepared.
                self._errors.add(gap)

    def missed(self, get):
        """Report write methods that had no stand-in for part of the setup.

        The app may build or replace its tools after its fixture has returned.
        Calls made since then went unseen, so nobody can rule out an early write.
        """
        if self._binding is None:
            return
        for where, name, spec in self._methods():
            if name not in self._writes:
                continue
            *parts, attr = spec["patch"].split(".")
            try:
                owner = _walk(_fixture(get, spec, where), parts, where)
                _method(owner, attr, where)
            except (WiringError, AttributeError, TypeError):
                continue  # install() reports what is wrong with the method itself.
            found = _function(inspect.getattr_static(owner, attr))
            if self._current.get((id(owner), attr)) is not found:
                self._errors.add(self._early(where))

    def _methods(self):
        for index, (name, spec) in enumerate(self._binding["wiring"]["methods"].items()):
            yield f"m{index}", name, spec

    def _early(self, where):
        return WiringError("early", where).diagnostic(self._binding["node"])

    def _place(self, owner, attr, method, storage):
        if attr in storage:
            stand_in = self.stand_in(method.__func__, attr)
            storage[attr] = bound = MethodType(stand_in, owner)
            self._undo.callback(_put_back, storage.get, storage.__setitem__, attr, bound, method)
            return stand_in
        home = next(cls for cls in type(owner).__mro__ if attr in vars(cls))
        found = vars(home)[attr]
        if any(found is stand_in for stand_in in self._current.values()):
            return found  # Another declared object has the same class.
        stand_in = self.stand_in(method.__func__, attr)
        put = partial(type.__setattr__, home)
        put(attr, stand_in)
        self._undo.callback(_put_back, vars(home).get, put, attr, stand_in, method.__func__)
        return stand_in

    def _watch_lookups(self, cls):
        """Notice a version of the host's own that setup uses and then removes again.

        Such a version never reaches the stand-in, and nothing is left of it when
        capture opens. The host still gets exactly what it looked up.
        """
        # A host can explicitly bind the default lookup. Only skip a hook we
        # already installed. _method() rejects a custom __getattribute__.
        default = object.__getattribute__
        if vars(cls).get("__getattribute__", default) is not default:
            return
        self._watch_lookup(cls, "__getattribute__", default)
        # Python tries __getattr__ only after the first lookup has raised.
        # Observe its return separately so a failed hasattr stays a non-event.
        # Only instance lookups matter. A fallback on the metaclass handles
        # attributes of the class itself.
        for base in cls.__mro__:
            if "__getattr__" in vars(base):
                self._watch_lookup(cls, "__getattr__", vars(base)["__getattr__"])
                break

    def _watch_lookup(self, cls, name, original):
        def lookup(obj, attr):
            if original is object.__getattribute__ or inspect.isfunction(original):
                value = original(obj, attr)
            else:
                # Preserve the receiver of static, class and descriptor fallbacks.
                bind = getattr(type(original), "__get__", None)
                method = original if bind is None else bind(original, obj, type(obj))
                value = method(attr)
            stand_in = self._current.get((id(obj), attr))
            # Two instances can share a function, even while a method from
            # one is temporarily assigned to the other.
            if stand_in is not None and not (
                type(value) is MethodType and value.__self__ is obj and value.__func__ is stand_in
            ):
                self._unobserved(obj, attr)
            return value

        own = name in vars(cls)
        try:
            type.__setattr__(cls, name, lookup)
        except TypeError:
            return  # Python does not let anyone change a built-in class.
        if name == "__getattribute__":
            _ORIGINALS[lookup] = original
        restore = partial(type.__setattr__, cls) if own else lambda n, _: type.__delattr__(cls, n)
        self._undo.callback(_put_back, vars(cls).get, restore, name, lookup, original)

    def stand_in(self, func, attr):
        @wraps(func)
        def call(*args, **kwargs):
            # An unbound Python method can receive its instance by keyword.
            # Normalize that form before matching the target or forwarding.
            if not args and inspect.isfunction(func):
                code = func.__code__
                if code.co_argcount and not code.co_posonlyargcount:
                    receiver = code.co_varnames[0]
                    if receiver in kwargs:
                        args = (kwargs.pop(receiver),)
            owner = args[0] if args else None
            wrapped, observer = self.observers.get((id(owner), attr), (None, None))
            if wrapped is func:
                return observer(*args[1:], **kwargs)
            if observer is None:
                self._unobserved(owner, attr)
            # Otherwise the host replaced this function, and capture wraps the
            # replacement. That one may well be calling here.
            return func(*args, **kwargs)

        _ORIGINALS[call] = func
        return call

    def _unobserved(self, owner, attr):
        target = id(owner), attr
        known, gap = self._gaps.get(target, (None, None))
        if _same(known, owner):
            if gap and not self._by_hand():
                self._errors.add(gap)
        elif self._binding is not None:
            self._called[target] = _reference(owner)


def _reset(storage, attr, own):
    if own is None:
        storage.pop(attr, None)
    else:
        storage[attr] = own


def _put_back(get, put, attr, ours, original):
    # The host may have replaced the method again. That version stays.
    if get(attr) is ours:
        put(attr, original)


def _reference(owner):
    # An app must be freed when the host drops it.
    try:
        return ref(owner)
    except TypeError:
        return lambda: owner


def _same(reference, owner):
    return reference is not None and reference() is owner
