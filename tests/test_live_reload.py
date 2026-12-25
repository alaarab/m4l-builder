"""live_reload: swapping a rebuilt device into the open Live set.

Live isn't available in CI, so ``FakeLive`` stands in for LiveMCP's remote
script: it keeps tracks of devices, answers the same commands, and (like a
real Max device) only shows a new device's parameters after a few polls.
"""

from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

import pytest

from m4l_builder.live_reload import (
    TIMED_OUT,
    LiveClient,
    LiveCommandError,
    LiveUnavailable,
    SlotCache,
    find_device_instances,
    reload_device,
    user_library_uri,
)


def _params(**values):
    params = [{"name": "Device On", "value": 1.0, "min": 0.0, "max": 1.0}]
    for name, (value, lo, hi) in values.items():
        params.append({"name": name, "value": value, "min": lo, "max": hi})
    return params


class FakeLive:
    """In-memory LiveMCP. ``build`` is what the rebuilt file loads as."""

    def __init__(self, tracks, build, *, has_replace=True, polls_until_loaded=2,
                 loads_at_end=False):
        self.tracks = tracks  # list of lists of device dicts
        self.build = build  # {"name":..., "params": [...]} for the new file
        self.has_replace = has_replace
        self.polls_until_loaded = polls_until_loaded
        self.loads_at_end = loads_at_end
        self.selected = (0, None)
        self.calls = []

    def _new_device(self):
        return {"name": self.build["name"], "class_name": "MxDeviceAudioEffect",
                "params": [dict(p) for p in self.build["params"]],
                "polls_left": self.polls_until_loaded}

    def call(self, command, params=None):
        params = params or {}
        self.calls.append((command, params))
        t, d = params.get("track_index"), params.get("device_index")
        if command == "get_session_info":
            return {"track_count": len(self.tracks)}
        if command == "get_track_info":
            return {"devices": [{"index": i, "name": dev["name"], "class_name": dev["class_name"]}
                                for i, dev in enumerate(self.tracks[t])]}
        if command == "get_all_tracks_info":
            return {"tracks": [{"index": i, "device_count": len(chain)}
                               for i, chain in enumerate(self.tracks)]}
        if command == "get_device_parameters":
            if d >= len(self.tracks[t]):
                raise LiveCommandError("get_device_parameters: Device index out of range")
            dev = self.tracks[t][d]
            if dev.get("polls_left", 0) > 0:  # patcher still loading
                dev["polls_left"] -= 1
                return {"device_name": dev["name"], "parameters": dev["params"][:1]}
            return {"device_name": dev["name"],
                    "parameters": [dict(p, index=i) for i, p in enumerate(dev["params"])]}
        if command == "replace_device":
            if not self.has_replace:
                raise LiveCommandError("replace_device: Unknown command: replace_device")
            self.tracks[t][d] = self._new_device()
            return {"in_place": True}
        if command == "select_device":
            self.selected = (t, d)
            return {}
        if command == "load_browser_item":
            chain = self.tracks[t]
            sel_t, sel_d = self.selected
            after_selection = sel_t == t and sel_d is not None and not self.loads_at_end
            at = sel_d + 1 if after_selection else len(chain)
            chain.insert(at, self._new_device())
            return {"loaded": True}
        if command == "move_device":
            self.tracks[t].insert(params["new_index"], self.tracks[t].pop(d))
            return {}
        if command == "delete_device":
            del self.tracks[t][d]
            return {}
        if command == "set_device_parameter":
            for p in self.tracks[t][d]["params"]:
                if p["name"] == params["parameter_name"]:
                    p["value"] = params["value"]
                    return {}
            raise LiveCommandError("Parameter not found")
        if command == "get_selected_track":
            return {"index": self.selected[0]}
        raise LiveCommandError(f"{command}: Unknown command: {command}")

    def names(self, track):
        return [dev["name"] for dev in self.tracks[track]]


def _device(name, params, cls="MxDeviceAudioEffect"):
    return {"name": name, "class_name": cls, "params": params}


@pytest.fixture
def library(tmp_path):
    folder = tmp_path / "User Library" / "Presets" / "Audio Effects" / "Max Audio Effect"
    folder.mkdir(parents=True)
    amxd = folder / "My Gain.amxd"
    amxd.write_bytes(b"ampf")
    return tmp_path / "User Library", amxd


def _no_sleep(_seconds):
    pass


def test_swaps_in_place_and_restores_values_by_name(library):
    root, amxd = library
    live = FakeLive(
        [[_device("EQ", _params()), _device("My Gain", _params(Gain=(-12.0, -70.0, 6.0))),
          _device("Utility", _params())]],
        build={"name": "My Gain", "params": _params(Gain=(0.0, -70.0, 12.0), Tone=(0.5, 0, 1))},
    )
    result = reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert live.names(0) == ["EQ", "My Gain", "Utility"]
    assert result.method == "replace_device"
    assert result.slots == [(0, 1)]
    gain = next(p for p in live.tracks[0][1]["params"] if p["name"] == "Gain")
    assert gain["value"] == -12.0
    assert result.restored == 1
    replace = [c for c in live.calls if c[0] == "replace_device"]
    assert replace[0][1]["uri"] == (
        "user_library/Presets/Audio Effects/Max Audio Effect/My Gain.amxd")


def test_old_livemcp_falls_back_to_load_beside_then_delete(library):
    root, amxd = library
    live = FakeLive(
        [[_device("EQ", _params()), _device("My Gain", _params(Gain=(-6.0, -70.0, 6.0))),
          _device("Utility", _params())]],
        build={"name": "My Gain", "params": _params(Gain=(0.0, -70.0, 6.0))},
        has_replace=False,
    )
    result = reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert live.names(0) == ["EQ", "My Gain", "Utility"]
    assert result.method == "delete+load"
    assert "without replace_device" in result.summary()
    assert live.tracks[0][1]["params"][1]["value"] == -6.0


def test_fallback_moves_a_copy_live_loaded_at_the_end_back_into_the_slot(library):
    """The installed LiveMCP on a real set: Live appended the new copy after
    the neighbour, so it has to be moved back, and values restored into it."""
    root, amxd = library
    live = FakeLive(
        [[_device("My Gain", _params(Gain=(-12.0, -70.0, 6.0))), _device("Utility", _params())]],
        build={"name": "My Gain", "params": _params(Gain=(0.0, -70.0, 12.0))},
        has_replace=False, loads_at_end=True,
    )
    result = reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert live.names(0) == ["My Gain", "Utility"]
    assert "polls_left" in live.tracks[0][0]
    assert live.tracks[0][0]["params"][1]["value"] == -12.0
    assert result.restored == 1
    assert ("move_device", {"track_index": 0, "device_index": 1, "new_index": 0}) in live.calls


def test_every_copy_is_swapped_and_renamed_copies_are_left_alone(library):
    root, amxd = library
    live = FakeLive(
        [[_device("My Gain", _params())],
         [_device("My Gain (vocals)", _params()), _device("My Gain", _params())],
         [_device("My Gain", _params(), cls="PluginDevice")]],
        build={"name": "My Gain", "params": _params()},
    )
    result = reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert result.slots == [(0, 0), (1, 1)]
    assert "polls_left" not in live.tracks[1][0]  # renamed copy untouched
    assert "polls_left" not in live.tracks[2][0]  # not a Max device


def test_values_are_clamped_to_the_new_range_and_missing_names_warned(library):
    root, amxd = library
    live = FakeLive(
        [[_device("My Gain", _params(Gain=(6.0, -70.0, 6.0), Drive=(0.8, 0.0, 1.0)))]],
        build={"name": "My Gain", "params": _params(Gain=(0.0, -24.0, 3.0))},
    )
    result = reload_device(live, amxd, library=root, sleep=_no_sleep)
    gain = next(p for p in live.tracks[0][0]["params"] if p["name"] == "Gain")
    assert gain["value"] == 3.0
    assert any("Drive" in w for w in result.warnings)


def test_keep_parameters_false_skips_the_snapshot(library):
    root, amxd = library
    live = FakeLive([[_device("My Gain", _params(Gain=(-6.0, -70.0, 6.0)))]],
                    build={"name": "My Gain", "params": _params(Gain=(0.0, -70.0, 6.0))})
    result = reload_device(live, amxd, library=root, keep_parameters=False, sleep=_no_sleep)
    assert result.restored == 0
    assert not [c for c in live.calls if c[0] == "set_device_parameter"]
    assert live.tracks[0][0]["params"][1]["value"] == 0.0  # new default kept


def test_device_not_in_the_set_is_loaded_onto_the_selected_track(library):
    root, amxd = library
    live = FakeLive([[_device("EQ", _params())], []],
                    build={"name": "My Gain", "params": _params()})
    live.selected = (1, None)
    result = reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert result.method == "load"
    assert result.loaded_onto == 1
    assert live.names(1) == ["My Gain"]
    assert "loaded onto track 2" in result.summary()


def test_slow_patcher_stops_waiting_at_the_timeout(library):
    root, amxd = library
    live = FakeLive([[_device("My Gain", _params(Gain=(-6.0, -70.0, 6.0)))]],
                    build={"name": "My Gain", "params": _params(Gain=(0.0, -70.0, 6.0))},
                    polls_until_loaded=10_000)
    now = [0.0]

    def tick(seconds):
        now[0] += seconds

    result = reload_device(live, amxd, library=root, settle_timeout=1.0,
                           clock=lambda: now[0], sleep=tick)
    assert result.restored == 0
    assert any("Gain" in w for w in result.warnings)


def test_other_command_errors_are_not_mistaken_for_an_old_livemcp(library):
    root, amxd = library

    class Refusing(FakeLive):
        def call(self, command, params=None):
            if command == "replace_device":
                raise LiveCommandError("replace_device: Browser item not found")
            return super().call(command, params)

    live = Refusing([[_device("My Gain", _params())]],
                    build={"name": "My Gain", "params": _params()})
    with pytest.raises(LiveCommandError, match="Browser item not found"):
        reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert live.names(0) == ["My Gain"]


def test_tracks_livemcp_cannot_describe_are_skipped_with_a_warning(library):
    root, amxd = library

    class GroupTrackBug(FakeLive):
        def call(self, command, params=None):
            if command == "get_track_info" and (params or {}).get("track_index") == 0:
                raise LiveCommandError(
                    "get_track_info: Main and Return Tracks have no 'Arm' state!")
            return super().call(command, params)

    live = GroupTrackBug([[], [_device("My Gain", _params())]],
                         build={"name": "My Gain", "params": _params()})
    result = reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert result.slots == [(1, 0)]
    assert any("1 track(s)" in w for w in result.warnings)


class SlowLoadLive(FakeLive):
    """Older LiveMCP on a big library: the load outlives LiveMCP's 15 s wait,
    so it replies with an error, but Live finishes the load anyway
    (``lands`` False: it never does)."""

    def __init__(self, *args, lands=True, **kwargs):
        super().__init__(*args, has_replace=False, **kwargs)
        self.lands = lands

    def call(self, command, params=None):
        if command == "load_browser_item":
            if self.lands:
                super().call(command, params)
            self.calls.append(("load_browser_item(timed out)", params))
            raise LiveCommandError(f"load_browser_item: {TIMED_OUT}")
        return super().call(command, params)


def test_fallback_waits_out_a_load_that_outlives_livemcps_timeout(library):
    root, amxd = library
    live = SlowLoadLive([[_device("EQ", _params()), _device("My Gain", _params())]],
                        build={"name": "My Gain", "params": _params()})
    result = reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert live.names(0) == ["EQ", "My Gain"]
    assert "polls_left" in live.tracks[0][1]  # the new copy, in the old slot
    assert result.method == "delete+load"


def test_a_load_that_never_lands_fails_without_deleting_the_old_copy(library):
    root, amxd = library
    live = SlowLoadLive([[_device("My Gain", _params())]],
                        build={"name": "My Gain", "params": _params()}, lands=False)
    now = [0.0]

    def tick(seconds):
        now[0] += seconds

    import m4l_builder.live_reload as lr
    original = lr._load

    def fast_clock_load(client, track_index, uri, count_before):
        return original(client, track_index, uri, count_before, timeout=2.0,
                        clock=lambda: now[0], sleep=tick)

    lr._load = fast_clock_load
    try:
        with pytest.raises(LiveCommandError, match="hadn't appeared"):
            reload_device(live, amxd, library=root, sleep=_no_sleep)
    finally:
        lr._load = original
    assert live.names(0) == ["My Gain"]
    assert "polls_left" not in live.tracks[0][0]


def test_first_load_waits_out_a_slow_load_too(library):
    root, amxd = library
    live = SlowLoadLive([[]], build={"name": "My Gain", "params": _params()})
    live.selected = (0, None)
    result = reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert result.method == "load"
    assert live.names(0) == ["My Gain"]


def _scans(live):
    return sum(1 for command, _ in live.calls if command == "get_track_info")


def test_cache_skips_the_scan_while_the_set_is_unchanged(library):
    root, amxd = library
    live = FakeLive([[_device("EQ", _params())], [_device("My Gain", _params())]],
                    build={"name": "My Gain", "params": _params()})
    cache = SlotCache()
    reload_device(live, amxd, library=root, sleep=_no_sleep, cache=cache)
    scans = _scans(live)
    assert scans >= 2
    result = reload_device(live, amxd, library=root, sleep=_no_sleep, cache=cache)
    # Only the track holding the copy is read again, to confirm its class.
    assert [p["track_index"] for c, p in live.calls if c == "get_track_info"][scans:] == [1]
    assert result.slots == [(1, 0)]


def test_cache_rescans_when_a_copy_is_added_elsewhere(library):
    root, amxd = library
    live = FakeLive([[_device("My Gain", _params())], []],
                    build={"name": "My Gain", "params": _params()})
    cache = SlotCache()
    reload_device(live, amxd, library=root, sleep=_no_sleep, cache=cache)
    live.tracks[1].append(_device("My Gain", _params()))  # user adds a copy
    result = reload_device(live, amxd, library=root, sleep=_no_sleep, cache=cache)
    assert result.slots == [(0, 0), (1, 0)]


def test_cache_never_swaps_a_device_that_moved_into_a_remembered_slot(library):
    root, amxd = library
    live = FakeLive([[_device("My Gain", _params()), _device("Utility", _params())]],
                    build={"name": "My Gain", "params": _params()})
    cache = SlotCache()
    reload_device(live, amxd, library=root, sleep=_no_sleep, cache=cache)
    live.tracks[0].reverse()  # same device count, different order
    result = reload_device(live, amxd, library=root, sleep=_no_sleep, cache=cache)
    assert live.names(0) == ["Utility", "My Gain"]
    assert result.slots == [(0, 1)]


def test_user_library_uri_rejects_files_outside_the_library(tmp_path):
    with pytest.raises(ValueError, match="isn't in the User Library"):
        user_library_uri(tmp_path / "build" / "My Gain.amxd", tmp_path / "User Library")


def test_find_device_instances_only_matches_max_devices():
    live = FakeLive([[_device("Gain", _params()), _device("Gain", _params(), cls="StereoGain")]],
                    build={"name": "Gain", "params": _params()})
    assert find_device_instances(live, "Gain") == [(0, 0)]


# --- LiveClient over a real socket ------------------------------------------


class _OneShotServer:
    """Answers each JSON line with ``respond(request)``, on a free local port."""

    def __init__(self, respond):
        self.respond = respond
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.requests = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        conn, _ = self.sock.accept()
        with conn:
            buf = b""
            while True:
                data = conn.recv(4096)
                if not data:
                    return
                buf += data
                while b"\n" in buf:
                    line, _, buf = buf.partition(b"\n")
                    request = json.loads(line)
                    self.requests.append(request)
                    reply = self.respond(request)
                    # Split the reply across two sends to exercise buffering.
                    raw = json.dumps(reply).encode() + b"\n"
                    conn.sendall(raw[:5])
                    conn.sendall(raw[5:])


def test_client_round_trip_and_error_reply():
    def respond(request):
        if request["type"] == "slow":
            return {"id": request["id"], "status": "error", "error": ""}
        if request["type"] == "boom":
            return {"id": request["id"], "status": "error",
                    "error": {"code": "x", "message": "Unknown command: boom"}}
        return {"id": request["id"], "status": "success", "result": {"echo": request["params"]}}

    server = _OneShotServer(respond)
    with LiveClient(port=server.port, timeout=2.0) as client:
        assert client.call("ping", {"a": 1}) == {"echo": {"a": 1}}
        with pytest.raises(LiveCommandError, match="Unknown command: boom"):
            client.call("boom")
        assert client.call("ping") == {"echo": {}}
        with pytest.raises(LiveCommandError, match="stopped waiting for Live"):
            client.call("slow")
    assert [r["id"] for r in server.requests] == [1, 2, 3, 4]


def test_client_reports_live_unavailable_when_nothing_listens():
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()  # nothing listens on this port now
    client = LiveClient(port=port, timeout=0.5)
    with pytest.raises(LiveUnavailable, match="Is Live open"):
        client.call("get_session_info")
    with pytest.raises(LiveUnavailable):  # and it keeps failing cleanly
        client.call("get_session_info")


def test_reload_rejects_a_build_outside_the_user_library(tmp_path):
    live = FakeLive([[]], build={"name": "x", "params": _params()})
    with pytest.raises(ValueError):
        reload_device(live, Path(tmp_path) / "x.amxd", library=tmp_path / "UL")


def test_client_reports_a_slow_reply_as_a_timeout_not_unreachable():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)  # accepts, never answers
    client = LiveClient(port=server.getsockname()[1], timeout=0.3)
    with pytest.raises(LiveUnavailable, match="didn't answer get_session_info within 0.3s"):
        client.call("get_session_info")
    server.close()


@pytest.mark.parametrize("replacement", [
    _device("Utility", _params()),
    _device("My Gain", _params(), cls="PluginDevice"),
    _device("My Gain", _params(), cls="MxDeviceInstrument"),
])
@pytest.mark.parametrize("keep", [True, False])
def test_reload_refuses_slot_changed_during_scan(library, replacement, keep):
    root, amxd = library

    class Reorder(FakeLive):
        def call(self, command, params=None):
            if command == "get_track_info" and params["track_index"] == 1:
                self.tracks[0][0] = replacement
            return super().call(command, params)

    live = Reorder([[_device("My Gain", _params())], []], _device("My Gain", _params()))
    with pytest.raises(LiveCommandError, match="slot changed"):
        reload_device(live, amxd, library=root, keep_parameters=keep, sleep=_no_sleep)
    assert live.tracks[0][0] is replacement
    assert not any(cmd == "replace_device" for cmd, _ in live.calls)


@pytest.mark.parametrize("change", ["unrelated", "wrong class", "extra", "renamed", "missing"])
def test_fallback_only_deletes_after_one_verified_insertion(library, change):
    root, amxd = library

    class ChangedChain(FakeLive):
        def call(self, command, params=None):
            result = super().call(command, params)
            if command == "load_browser_item":
                track = self.tracks[0]
                if change == "unrelated":
                    track[1]["name"] = "Delay"
                    raise LiveCommandError(TIMED_OUT)
                if change == "wrong class":
                    track[1]["class_name"] = "PluginDevice"
                if change == "extra":
                    track.append(_device("Other", _params()))
                if change == "renamed":
                    track[-1]["name"] = "Other"
                if change == "missing":
                    track.pop(1)
            return result

    old = _device("My Gain", _params())
    live = ChangedChain([[old, _device("EQ", _params())]], _device("My Gain", _params()),
                        has_replace=False)
    with pytest.raises(LiveCommandError, match="nothing deleted"):
        reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert live.tracks[0][0] is old
    assert not any(cmd == "delete_device" for cmd, _ in live.calls)


def test_fallback_refuses_adjacent_copies_before_loading(library):
    root, amxd = library
    first = _device("My Gain", _params(Gain=(-6, -70, 6)))
    second = _device("My Gain", _params(Gain=(-12, -70, 6)))
    live = FakeLive([[first, second]], _device("My Gain", _params(Gain=(0, -70, 6))),
                    has_replace=False)
    with pytest.raises(LiveCommandError, match="adjacent copies"):
        reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert live.tracks[0] == [first, second]
    assert not any(cmd == "load_browser_item" for cmd, _ in live.calls)


def test_fallback_refuses_ambiguous_append_beside_another_copy(library):
    root, amxd = library
    live = FakeLive([[_device("My Gain", _params()), _device("EQ", _params()),
                      _device("My Gain", _params())]], _device("My Gain", _params()),
                    has_replace=False, loads_at_end=True)
    with pytest.raises(LiveCommandError, match="nothing deleted"):
        reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert not any(cmd == "delete_device" for cmd, _ in live.calls)


class InterruptedRestore(FakeLive):
    def __init__(self, fail_on):
        super().__init__([[_device("My Gain", _params(Gain=(-9, -70, 6), Tone=(1, 0, 1)))]],
                         _device("My Gain", _params(Gain=(0, -70, 6), Tone=(0, 0, 1))))
        self.fail_on = fail_on
        self.replaced = False

    def call(self, command, params=None):
        if command == "replace_device":
            self.replaced = True
            if self.fail_on == "replace_device":
                super().call(command, params)
                self.fail_on = "disabled"
                raise LiveUnavailable("lost reply")
        elif self.replaced and (command == self.fail_on
                                or (params or {}).get("parameter_name") == self.fail_on):
            self.fail_on = "disabled"
            raise LiveUnavailable("lost connection")
        return super().call(command, params)


@pytest.mark.parametrize("fail_on", ["replace_device", "get_device_parameters", "Gain", "Tone"])
def test_reload_resumes_pending_values_before_next_snapshot(library, fail_on):
    root, amxd = library
    live = InterruptedRestore(fail_on)
    cache = SlotCache()
    with pytest.raises(LiveUnavailable):
        reload_device(live, amxd, library=root, cache=cache, sleep=_no_sleep)
    if fail_on == "Tone":
        live.tracks[0][0]["params"][1]["value"] = -4  # already restored, edited again
    reload_device(live, amxd, library=root, cache=cache, sleep=_no_sleep)
    assert [p["value"] for p in live.tracks[0][0]["params"]] == [
        1, -4 if fail_on == "Tone" else -9, 1]
    assert not cache.pending


def test_pending_values_are_never_written_to_a_changed_slot(library):
    root, amxd = library
    live = InterruptedRestore("Gain")
    cache = SlotCache()
    with pytest.raises(LiveUnavailable):
        reload_device(live, amxd, library=root, cache=cache, sleep=_no_sleep)
    live.tracks[0][0]["class_name"] = "PluginDevice"
    with pytest.raises(LiveCommandError, match="slot changed"):
        reload_device(live, amxd, library=root, cache=cache, sleep=_no_sleep)
    assert not any(cmd == "set_device_parameter" for cmd, _ in live.calls)
    # Reported once; a restored slot reloads again on the next save.
    live.tracks[0][0]["class_name"] = "MxDeviceAudioEffect"
    assert reload_device(live, amxd, library=root, cache=cache,
                         sleep=_no_sleep).method == "replace_device"


def test_cache_never_swaps_a_plugin_that_took_the_same_name(library):
    root, amxd = library
    live = FakeLive([[_device("My Gain", _params(Gain=(-9, -70, 6)))]],
                    _device("My Gain", _params(Gain=(0, -70, 6))))
    cache = SlotCache()
    reload_device(live, amxd, library=root, cache=cache, sleep=_no_sleep)
    live.tracks[0][0]["class_name"] = "PluginDevice"
    live.calls.clear()
    live.selected = (0, None)
    reload_device(live, amxd, library=root, cache=cache, sleep=_no_sleep)
    assert live.tracks[0][0]["class_name"] == "PluginDevice"
    assert not any(cmd == "replace_device" for cmd, _ in live.calls)


def test_incomplete_scan_never_inserts_a_duplicate_device(library):
    root, amxd = library

    class Incomplete(FakeLive):
        def call(self, command, params=None):
            if command == "get_track_info" and params["track_index"] == 1:
                raise LiveCommandError(f"get_track_info: {TIMED_OUT}")
            return super().call(command, params)

    live = Incomplete([[], [_device("My Gain", _params())]], _device("My Gain", _params()))
    with pytest.raises(LiveCommandError):
        reload_device(live, amxd, library=root, sleep=_no_sleep)
    assert live.names(0) == []
    assert not any(cmd == "load_browser_item" for cmd, _ in live.calls)
