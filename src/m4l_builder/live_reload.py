"""Reload a rebuilt device into the open Live set through LiveMCP.

LiveMCP's remote script runs inside Live and listens on ``127.0.0.1:9877``.
It speaks JSON lines: one ``{"id", "type", "params"}`` request per line and
one ``{"id", "status", "result" | "error"}`` reply per line.

:func:`reload_device` finds every copy of a device on the set's tracks and
swaps each for the rebuilt ``.amxd`` in the same chain slot, then restores
the old parameter values by name. When the device isn't in the set yet, it
loads it from the User Library onto the selected track.

Stdlib only, like the rest of the package.
"""

from __future__ import annotations

import json
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .paths import user_library

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9877

# What a LiveCommandError says when LiveMCP stopped waiting for Live's main
# thread (it replies with an empty error). The command may still complete.
TIMED_OUT = "LiveMCP stopped waiting for Live (the command may still finish)"

# Max devices report one of these Live class names.
_MAX_DEVICE_CLASSES = ("MxDeviceAudioEffect", "MxDeviceInstrument", "MxDeviceMidiEffect")


class LiveUnavailable(ConnectionError):
    """Live isn't running, or LiveMCP's remote script isn't listening."""


class LiveCommandError(RuntimeError):
    """LiveMCP ran a command and reported an error."""


class LiveClient:
    """A small JSON-lines client for LiveMCP's remote script.

    Connects on first use. Any socket failure closes the connection and
    raises :class:`LiveUnavailable`, so the next call reconnects. The default
    timeout is longer than LiveMCP's own 15 s limit on main-thread commands,
    so a slow command comes back as LiveMCP's error rather than a dropped socket.
    """

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 timeout: float = 30.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buffer = b""
        self._next_id = 0

    def __enter__(self) -> LiveClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        self._buffer = b""

    def call(self, command: str, params: dict[str, Any] | None = None) -> Any:
        """Send one command and return its ``result``."""
        self._next_id += 1
        request_id = self._next_id
        payload = json.dumps({"id": request_id, "type": command, "params": params or {}})
        try:
            if self._sock is None:
                self._sock = socket.create_connection((self.host, self.port), self.timeout)
            self._sock.settimeout(self.timeout)
            self._sock.sendall(payload.encode("utf-8") + b"\n")
            line = self._read_line()
        except TimeoutError as exc:
            self.close()
            raise LiveUnavailable(
                f"LiveMCP didn't answer {command} within {self.timeout:g}s") from exc
        except OSError as exc:
            self.close()
            raise LiveUnavailable(
                f"can't reach LiveMCP at {self.host}:{self.port} ({exc}). Is Live open "
                "with LiveMCP selected as a Control Surface?") from exc
        try:
            reply = json.loads(line)
        except ValueError as exc:
            self.close()
            raise LiveUnavailable(f"LiveMCP sent a reply that isn't JSON: {line[:200]!r}") from exc
        if reply.get("id") not in (None, request_id):
            self.close()
            raise LiveUnavailable(
                f"LiveMCP answered request {reply.get('id')} while waiting for {request_id}")
        if reply.get("status") == "error":
            error = reply.get("error") or reply.get("message")
            if isinstance(error, dict):
                error = error.get("message") or json.dumps(error)
            if not error:  # LiveMCP's main-thread wait ran out; Live may still finish
                error = TIMED_OUT
            raise LiveCommandError(f"{command}: {error}")
        return reply.get("result", {})

    def _read_line(self) -> bytes:
        assert self._sock is not None
        while b"\n" not in self._buffer:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ConnectionError("LiveMCP closed the connection")
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line


@dataclass
class ReloadResult:
    """What :func:`reload_device` did."""

    device_name: str
    method: str  # "replace_device", "delete+load", or "load" (wasn't in the set)
    slots: list[tuple[int, int]] = field(default_factory=list)  # (track, device) swapped
    loaded_onto: int | None = None  # track index, when method is "load"
    restored: int = 0  # parameter values written back
    seconds: float = 0.0
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if self.method == "load":
            where = f"not in the set yet, loaded onto track {(self.loaded_onto or 0) + 1}"
        else:
            copies = len(self.slots)
            where = f"swapped {copies} cop{'y' if copies == 1 else 'ies'} in place"
            if self.method == "delete+load":
                where += " (LiveMCP without replace_device: loaded beside, old copy deleted)"
            if self.restored:
                where += f", restored {self.restored} parameter values"
        return f"{self.device_name}: {where} in {self.seconds:.2f}s"


def user_library_uri(amxd_path: str | Path, library: Path | None = None) -> str:
    """The LiveMCP browser path for a file inside the User Library.

    LiveMCP walks ``user_library/<folders>/<file>`` folder by folder, which is
    much faster than searching the whole browser.
    """
    library = (library or user_library()).resolve()
    path = Path(amxd_path).resolve()
    try:
        relative = path.relative_to(library)
    except ValueError:
        raise ValueError(
            f"{path} isn't in the User Library ({library}); Live can only load "
            "devices it can see in its browser") from None
    return "user_library/" + relative.as_posix()


def find_device_instances(client: LiveClient, name: str,
                          unreadable: list[int] | None = None) -> list[tuple[int, int]]:
    """``(track_index, device_index)`` of every Max device called ``name``
    on the set's tracks (top level of each track's chain).

    A track LiveMCP can't describe is skipped and its index appended to
    ``unreadable``: older LiveMCP versions fail ``get_track_info`` on group
    tracks because they read the arm state, which group tracks don't have.
    """
    return list(_scan_devices(client, name, unreadable, best_effort=True))


def _scan_devices(client: LiveClient, name: str,
                  unreadable: list[int] | None, *, best_effort: bool = False,
                  ) -> dict[tuple[int, int], str]:
    track_count = int(client.call("get_session_info").get("track_count", 0))
    found = {}
    for track_index in range(track_count):
        try:
            info = client.call("get_track_info", {"track_index": track_index})
        except LiveCommandError as exc:
            # Only older versions' group track failure is safe to skip. After any
            # other one, a copy could be missed and loaded a second time.
            if not best_effort and "have no 'Arm' state" not in str(exc):
                raise
            if unreadable is not None:
                unreadable.append(track_index)
            continue
        for device in info.get("devices", []):
            if device.get("name") == name and device.get("class_name") in _MAX_DEVICE_CLASSES:
                found[track_index, int(device["index"])] = device["class_name"]
    return found


def _device_params(client: LiveClient, track_index: int,
                   device_index: int, expected_class: str | None = None) -> tuple[str | None, list[dict]]:
    """The device's name and parameters, checking the class when provided."""
    result = client.call("get_device_parameters",
                         {"track_index": track_index, "device_index": device_index})
    device_class = result.get("class_name") or result.get("device_class_name")
    if expected_class and device_class and device_class != expected_class:
        raise LiveCommandError("device class changed during reload")
    return result.get("device_name"), list(result.get("parameters", []))


@dataclass
class _PendingRestore:
    slot: tuple[int, int]
    device_class: str
    remaining: list[dict]


@dataclass
class SlotCache:
    """Where each device was last found, for a watch that reloads repeatedly.

    Each LiveMCP call costs a few tenths of a second inside Live, so scanning
    every track on every save is the slow part of a reload on a big set. With
    a cache, a reload first reads every track's device count in one call; if
    nothing changed since the last scan and each remembered slot still holds
    the device, the scan is skipped. Anything else rescans.
    """

    layout: list[int] | None = None
    slots: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    warnings: dict[str, list[str]] = field(default_factory=dict)
    classes: dict[str, dict[tuple[int, int], str]] = field(default_factory=dict)
    pending: dict[str, _PendingRestore] = field(default_factory=dict)


def _layout(client: LiveClient) -> list[int] | None:
    """Device count per track, or None when LiveMCP can't list every track
    (older versions fail on group tracks)."""
    try:
        tracks = client.call("get_all_tracks_info").get("tracks", [])
    except LiveCommandError:
        return None
    return [int(t.get("device_count", 0)) for t in tracks]


def _swap(client: LiveClient, track_index: int, device_index: int, uri: str,
          use_replace: bool, name: str, expected_class: str | None) -> bool:
    """Put the item at ``uri`` in this slot. Returns whether ``replace_device``
    was used (False once the installed LiveMCP turns out not to have it)."""
    slot = {"track_index": track_index, "device_index": device_index}
    if use_replace:
        try:
            client.call("replace_device", {**slot, "uri": uri})
            return True
        except LiveCommandError as exc:
            if "Unknown command" not in str(exc):
                raise
    # Older LiveMCP: load the new copy, delete the old one, then move the new
    # one into the old slot. Live puts a loaded device after the selected one
    # or at the end of the chain, so find where it actually landed.
    before = _check_slot(client, track_index, device_index, name, expected_class)
    # Older versions expose no stable instance IDs. An insertion beside
    # another identical copy would make their individual settings ambiguous.
    if any(d.get("name") == name and d.get("class_name") == before[device_index]["class_name"]
           for d in before[device_index + 1:device_index + 2]):
        raise LiveCommandError(f"adjacent copies of {name} need LiveMCP with replace_device")
    client.call("select_device", slot)
    _load(client, track_index, uri, len(before))
    after = _chain(client, track_index)
    landed = _inserted_at(before, after, device_index)
    client.call("delete_device", slot)
    if landed - 1 != device_index:
        client.call("move_device", {"track_index": track_index, "device_index": landed - 1,
                                    "new_index": device_index})
    return False


def _inserted_at(before: list[dict], after: list[dict], original: int) -> int:
    """Require the original chain plus one matching copy after the target."""
    old = [(d.get("name"), d.get("class_name")) for d in before]
    new = [(d.get("name"), d.get("class_name")) for d in after]
    if len(new) == len(old) + 1:
        matches = [i for i in range(original + 1, len(new))
                   if new[i] == old[original] and new[:i] + new[i + 1:] == old]
        if len(matches) == 1:
            return matches[0]
    raise LiveCommandError("couldn't confirm the new copy in the chain; nothing deleted")


def _chain(client: LiveClient, track_index: int) -> list[dict]:
    return list(client.call("get_track_info", {"track_index": track_index}).get("devices", []))


def _check_slot(client: LiveClient, track_index: int, device_index: int,
                name: str, expected_class: str | None) -> list[dict]:
    chain = _chain(client, track_index)
    device = chain[device_index] if 0 <= device_index < len(chain) else {}
    if (device.get("index") != device_index or device.get("name") != name
            or device.get("class_name") not in _MAX_DEVICE_CLASSES
            or (expected_class and device.get("class_name") != expected_class)):
        raise LiveCommandError(f"slot changed before replacing {name}")
    return chain


def _load(client: LiveClient, track_index: int, uri: str, count_before: int,
          timeout: float = 120.0, clock: Callable[[], float] = time.monotonic,
          sleep: Callable[[float], None] = time.sleep) -> None:
    """``load_browser_item``, waiting out LiveMCP's 15 s limit if Live is slow.

    Older LiveMCP searches the whole browser by URI before it tries the
    folder path, which can take longer than LiveMCP waits for Live. The load
    still lands, so on that error watch the track until the device shows up.
    """
    try:
        client.call("load_browser_item", {"track_index": track_index, "uri": uri})
        return
    except LiveCommandError as exc:
        if TIMED_OUT not in str(exc):
            raise
    deadline = clock() + timeout
    while len(_chain(client, track_index)) <= count_before:
        if clock() >= deadline:
            raise LiveCommandError(
                f"load_browser_item: {uri} hadn't appeared after {timeout:g}s")
        sleep(0.25)


def _wait_for_parameters(client: LiveClient, track_index: int, device_index: int,
                         name: str, want: set[str], timeout: float,
                         clock: Callable[[], float], sleep: Callable[[float], None]) -> list[dict]:
    """A Max device's parameters appear once its patcher loads, a moment
    after Live adds the device. Poll until every name we want shows up, or
    until the patcher has clearly loaded (more than "Device On") and the list
    has stopped changing, which is what a build that dropped a dial looks like."""
    deadline = clock() + timeout
    previous: set[str] | None = None
    while True:
        current_name, params = _device_params(client, track_index, device_index)
        if current_name != name:
            raise LiveCommandError(f"slot changed while restoring {name}")
        names = {str(p.get("name")) for p in params}
        if want <= names or clock() >= deadline:
            return params
        if names == previous and names - {"Device On"}:
            return params
        previous = names
        sleep(0.05)


def _restore(client: LiveClient, track_index: int, device_index: int,
             before: list[dict], after: list[dict]) -> int:
    """Write the old values back by parameter name, clamped to the new range.
    A renamed or removed parameter is left at its new default."""
    current = {p["name"]: p for p in after}
    restored = 0
    for old in before.copy():
        new = current.get(old.get("name"))
        if new is not None:
            value = min(max(float(old["value"]), float(new["min"])), float(new["max"]))
            if value != float(new["value"]):
                client.call("set_device_parameter", {
                    "track_index": track_index, "device_index": device_index,
                    "parameter_name": new["name"], "value": value,
                })
                restored += 1
        # Only retire a write once Live has acknowledged it.
        before.pop(0)
    return restored


def reload_device(client: LiveClient, amxd_path: str | Path, *,
                  library: Path | None = None, keep_parameters: bool = True,
                  settle_timeout: float = 5.0, cache: SlotCache | None = None,
                  clock: Callable[[], float] = time.monotonic,
                  sleep: Callable[[float], None] = time.sleep) -> ReloadResult:
    """Swap every copy of the device built at ``amxd_path`` for the new build.

    Matches devices by name (the file name without ``.amxd``), so a copy the
    user renamed in Live is left alone. Raises :class:`LiveUnavailable` when
    LiveMCP can't be reached and :class:`LiveCommandError` when Live refuses.
    Pass the same ``cache`` to repeated calls to skip rescanning the set.
    """
    start = clock()
    path = Path(amxd_path)
    name = path.stem
    uri = user_library_uri(path, library)

    # Finish the interrupted swap before taking another snapshot. Otherwise
    # the next save would treat the new patcher's defaults as user settings.
    if cache is not None and uri in cache.pending and keep_parameters:
        pending = cache.pending[uri]
        try:
            _check_slot(client, *pending.slot, name, pending.device_class)
            wanted = {p["name"] for p in pending.remaining}
            current = _wait_for_parameters(client, *pending.slot, name, wanted,
                                           settle_timeout, clock, sleep)
            _restore(client, *pending.slot, pending.remaining, current)
        except LiveCommandError as exc:
            # A removed device or a refused value won't recover. Report it once
            # so the next save can reload again.
            if TIMED_OUT not in str(exc):
                del cache.pending[uri]
            raise
        del cache.pending[uri]

    layout = _layout(client) if cache is not None else None
    classes: dict[tuple[int, int], str] = {}
    slots: list[tuple[int, int]] | None = None
    befores: dict[tuple[int, int], list[dict]] = {}
    warnings: list[str] = []
    if cache is not None and layout is not None and layout == cache.layout \
            and cache.slots.get(name) and name in cache.classes:
        slots = list(cache.slots[name])
        classes = cache.classes.get(name, {})
        warnings = list(cache.warnings.get(name, []))
        for slot in slots:  # each remembered slot must still hold the device
            try:
                device_name, params = _device_params(client, *slot, classes.get(slot))
                # The parameter reply may omit the class, so a plug-in with the
                # same name would pass on its name alone.
                _check_slot(client, *slot, name, classes.get(slot))
            except LiveCommandError:
                device_name, params = None, []
            if device_name != name:
                slots, befores, warnings = None, {}, []
                break
            befores[slot] = params
    if slots is None:
        unreadable: list[int] = []
        classes = _scan_devices(client, name, unreadable)
        slots = list(classes)
        if unreadable:
            warnings.append(
                f"couldn't list devices on {len(unreadable)} track(s) (group tracks need "
                "a newer LiveMCP), so copies there weren't reloaded")
        if cache is not None and slots:
            cache.layout = layout
            cache.slots[name] = list(slots)
            cache.classes[name] = classes
            cache.warnings[name] = list(warnings)

    if not slots:
        track = client.call("get_selected_track")
        track_index = track.get("index", track.get("track_index"))
        if track_index is None:
            raise LiveCommandError(
                f"{name} isn't in the set and no track is selected to load it onto")
        track_index = int(track_index)
        _load(client, track_index, uri, len(_chain(client, track_index)))
        return ReloadResult(name, "load", [], loaded_onto=track_index,
                            seconds=clock() - start, warnings=warnings)

    result = ReloadResult(name, "replace_device", slots, warnings=warnings)
    use_replace = True
    for track_index, device_index in slots:
        slot = track_index, device_index
        # A full scan or an earlier swap can take seconds. Check again at
        # the point of use, even if parameter restoration is disabled.
        if slot in befores and len(slots) == 1:
            before = befores[slot]
        else:
            current_name, before = _device_params(client, *slot)
            if current_name != name:
                raise LiveCommandError(f"slot changed before replacing {name}")
            _check_slot(client, *slot, name, classes.get(slot))
        if not keep_parameters:
            before = []
        if cache is not None and before:
            # A lost reply doesn't tell us whether Live performed the swap.
            cache.pending[uri] = _PendingRestore(slot, classes[slot], before)
        try:
            use_replace = _swap(client, *slot, uri, use_replace, name, classes[slot])
        except LiveCommandError as exc:
            if cache is not None and TIMED_OUT not in str(exc):
                cache.pending.pop(uri, None)
            raise
        if not use_replace:
            result.method = "delete+load"
        now_there = _device_params(client, *slot, classes[slot])[0]
        if now_there != name:
            result.warnings.append(
                f"track {track_index + 1}: slot {device_index + 1} holds "
                f"{now_there or 'nothing'} after the swap; values not restored")
            if cache is not None:
                cache.slots.pop(name, None)
                cache.pending.pop(uri, None)
            continue
        if before:
            want = {p["name"] for p in before}
            after = _wait_for_parameters(client, track_index, device_index, name, want,
                                         settle_timeout, clock, sleep)
            missing = want - {p.get("name") for p in after}
            if missing:
                result.warnings.append(
                    f"track {track_index + 1}: not restored (gone or not loaded yet): "
                    + ", ".join(sorted(missing)))
            result.restored += _restore(client, track_index, device_index, before, after)
        if cache is not None:
            cache.pending.pop(uri, None)
    result.seconds = clock() - start
    return result
