"""Tests for the reusable LiveMCP bridge helpers."""

import json
import shutil
import subprocess

import pytest

from m4l_builder import AudioEffect, Instrument, enable_livemcp_bridge
from m4l_builder.livemcp_bridge import (
    BRIDGE_CAPABILITIES,
    BRIDGE_COMMANDS,
    BRIDGE_RUNTIME_FILENAME,
    BRIDGE_SCHEMA_FILENAME,
    BRIDGE_SERVER_FILENAME,
    DEFAULT_BRIDGE_PORT,
    _mix_color,
    bridge_runtime_js,
    bridge_schema,
    bridge_server_js,
    build_livemcp_bridge_demo,
)


def _boxes(device):
    return {
        box["box"]["id"]: box["box"]
        for box in device.to_patcher()["patcher"]["boxes"]
    }


class TestBridgeSchema:
    def test_schema_has_required_top_level_fields(self):
        schema = bridge_schema()

        assert schema["protocol_version"] == 1
        assert schema["host"] == "127.0.0.1"
        assert schema["transport"] == "tcp-json-lines"
        assert schema["session_mode"] == "selected-device-server"
        assert schema["capabilities"] == BRIDGE_CAPABILITIES
        assert "commands" in schema

    def test_schema_covers_required_commands(self):
        schema = bridge_schema()

        for command in [
            "get_max_bridge_info",
            "find_device_session",
            "show_editor",
            "get_current_patcher",
            "list_boxes",
            "get_box_attrs",
            "set_box_attrs",
            "create_box",
            "connect_boxes",
            "disconnect_boxes",
            "delete_box",
            "set_presentation_rect",
            "set_presentation_mode",
            "save_device",
        ]:
            assert command in schema["commands"]

    def test_python_command_table_matches_schema(self):
        schema = bridge_schema()
        assert set(schema["commands"]) == set(BRIDGE_COMMANDS)


class TestBridgeEmbedding:
    def test_enable_bridge_embeds_runtime_objects_on_existing_device(self):
        device = AudioEffect("Bridge Ready", width=320, height=140)

        metadata = enable_livemcp_bridge(device)
        boxes = _boxes(device)

        assert metadata["port"] == DEFAULT_BRIDGE_PORT
        assert boxes["livemcp_bridge_runtime"]["text"] == "js %s" % BRIDGE_RUNTIME_FILENAME
        assert boxes["livemcp_bridge_server"]["text"] == (
            "node.script %s @autostart 1 @watch 0" % BRIDGE_SERVER_FILENAME
        )
        assert boxes["livemcp_bridge_thisdevice"]["text"] == "live.thisdevice"

    def test_enable_bridge_can_attach_to_non_audio_devices(self):
        device = Instrument("Bridge Synth", width=360, height=180)

        enable_livemcp_bridge(device)
        boxes = _boxes(device)

        assert "livemcp_bridge_runtime" in boxes
        assert "obj-plugin" not in boxes

    def test_enable_bridge_rejects_duplicate_prefix(self):
        device = AudioEffect("Dup", width=300, height=120)
        enable_livemcp_bridge(device, prefix="dup_bridge")

        with pytest.raises(ValueError, match="already exist"):
            enable_livemcp_bridge(device, prefix="dup_bridge")

    def test_enable_bridge_include_ui_alias_adds_compact_badge(self):
        device = AudioEffect("Badge", width=220, height=68)

        enable_livemcp_bridge(device, include_ui=True)
        boxes = _boxes(device)

        assert boxes["livemcp_bridge_accent"]["presentation_rect"] == [10, 10, 4, 48]
        assert boxes["livemcp_bridge_target"]["text"] == "Ready for patch edits."

    def test_demo_contains_named_target(self):
        device = build_livemcp_bridge_demo()
        boxes = _boxes(device)

        assert device.width == 220
        assert device.height == 68
        assert boxes["bridge_demo_accent"]["presentation_rect"] == [10, 10, 4, 48]
        assert boxes["bridge_demo_target"]["varname"] == "bridge_demo_target"
        assert boxes["bridge_demo_target"]["presentation_rect"] == [22, 27, 188, 14]
        assert boxes["bridge_demo_target"]["text"] == "Ready for patch edits."

    def test_demo_registers_support_files(self):
        device = build_livemcp_bridge_demo()
        patcher = device.to_patcher()
        deps = {dep["name"] for dep in patcher["patcher"]["dependency_cache"]}

        assert BRIDGE_RUNTIME_FILENAME in deps
        assert BRIDGE_SERVER_FILENAME in deps
        assert BRIDGE_SCHEMA_FILENAME in deps

    def test_build_writes_sidecars(self, tmp_path):
        device = build_livemcp_bridge_demo(port=DEFAULT_BRIDGE_PORT)
        output = tmp_path / "LiveMCP Bridge Demo.amxd"

        written = device.build(str(output))

        assert written > 0
        assert output.exists()
        assert (tmp_path / BRIDGE_RUNTIME_FILENAME).exists()
        assert (tmp_path / BRIDGE_SERVER_FILENAME).exists()
        schema_path = tmp_path / BRIDGE_SCHEMA_FILENAME
        assert schema_path.exists()
        assert json.loads(schema_path.read_text())["port"] == DEFAULT_BRIDGE_PORT


class TestBridgeSources:
    def test_runtime_source_mentions_required_operations(self):
        source = bridge_runtime_js()

        for snippet in [
            'command === "find_device_session"',
            'command === "set_box_attrs"',
            'command === "create_box"',
            'command === "connect_boxes"',
            'command === "save_device"',
            'this.patcher.message("front")',
            'this.patcher.message("write")',
            'this.patcher.remove(obj)',
        ]:
            assert snippet in source

    def test_server_source_embeds_transport_contract(self):
        source = bridge_server_js()

        assert '"get_max_bridge_info"' in source
        assert '"selected-device-server"' in source
        assert "127.0.0.1" in source
        assert str(DEFAULT_BRIDGE_PORT) in source

    def test_generated_js_parses_with_node_when_available(self, tmp_path):
        node = shutil.which("node")
        if not node:
            return

        runtime_path = tmp_path / BRIDGE_RUNTIME_FILENAME
        server_path = tmp_path / BRIDGE_SERVER_FILENAME
        runtime_path.write_text(bridge_runtime_js())
        server_path.write_text(bridge_server_js())

        subprocess.run([node, "--check", str(runtime_path)], check=True)
        subprocess.run([node, "--check", str(server_path)], check=True)


class TestMixColor:
    """_mix_color validates RGBA inputs instead of raising a bare IndexError."""

    def test_midpoint_mix(self):
        result = _mix_color([0.0, 0.0, 0.0, 1.0], [1.0, 1.0, 1.0, 1.0], 0.5)
        assert result == [0.5, 0.5, 0.5, 1.0]

    def test_amount_is_clamped(self):
        white = [1.0, 1.0, 1.0, 1.0]
        black = [0.0, 0.0, 0.0, 0.0]
        assert _mix_color(black, white, 2.0) == white
        assert _mix_color(black, white, -1.0) == black

    def test_rgb_without_alpha_raises_valueerror(self):
        with pytest.raises(ValueError, match="RGBA"):
            _mix_color([1.0, 0.0, 0.0], [0.0, 0.0, 0.0, 1.0], 0.5)


def _run_bridge(scenario):
    """Execute the generated server and runtime without Max or a listening socket."""
    harness = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const {server, runtime, scenario} = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
let connect;
const handlers = {}, requests = [], timers = new Set();
const net = {createServer(attach) {
    connect = attach;
    return {on() {}, listen() {}, close() {}};
}};
const max = {
    addHandler(name, fn) { handlers[name] = fn; },
    outlet(name, text) { requests.push(JSON.parse(text)); },
    post() {}
};
vm.runInNewContext(server, {
    require(name) { return {net, "max-api": max}[name]; },
    setTimeout(fn) { timers.add(fn); return fn; },
    clearTimeout(fn) { timers.delete(fn); },
});
function client() {
    const events = {}, replies = [];
    connect({
        setEncoding() {},
        on(name, fn) { events[name] = fn; },
        write(text) { replies.push(JSON.parse(text)); }
    });
    return {
        replies, close() { events.close(); },
        send(id, type = "list_boxes") { return events.data(JSON.stringify({id, type}) + "\n"); }
    };
}
function reply(payload) { handlers.bridge_response_json(JSON.stringify(payload)); }
const responses = [];
const context = {patcher: {}, outlet(_, name, text) { responses.push(JSON.parse(text)); }};
vm.runInNewContext(runtime, context);
eval("(async () => {" + scenario + "})()").catch(err => { console.error(err); process.exitCode = 1; });
"""
    payload = {"server": bridge_server_js(), "runtime": bridge_runtime_js(), "scenario": scenario}
    subprocess.run(["node", "-e", harness], input=json.dumps(payload), text=True, check=True,
                   timeout=10)


def test_bridge_routes_overlapping_client_ids_and_preserves_zero():
    _run_bridge("""
        const a = client(), b = client();
        await Promise.all([a.send(1), b.send(1), a.send(0)]);
        const [first, second, zero] = requests;
        assert.notEqual(first.id, second.id);
        reply({id: second.id, result: "second"});
        reply({id: zero.id, result: "zero"});
        reply({id: first.id, result: "first"});
        assert.deepEqual(a.replies, [{id: 0, result: "zero"}, {id: 1, result: "first"}]);
        assert.deepEqual(b.replies, [{id: 1, result: "second"}]);
        assert.equal(timers.size, 0);
        context.bridge_request_json(JSON.stringify({id: 0, command: "unknown"}));
        assert.equal(responses[0].id, 0);
    """)


def test_bridge_ignores_late_replies_after_disconnect_and_timeout():
    _run_bridge("""
        const a = client(), b = client();
        await a.send(1);
        a.close();
        assert.equal(timers.size, 0);
        await b.send(1);
        reply({id: requests[0].id, result: "closed"});
        assert.deepEqual(b.replies, []);
        const [timeout] = timers;
        timers.delete(timeout);
        timeout();
        assert.equal(b.replies[0].error.code, "max/bridge-timeout");
        assert.equal(b.replies[0].id, 1);
        await b.send(1);
        reply({id: requests[1].id, result: "late"});
        reply({id: requests[2].id, result: "current"});
        assert.equal(b.replies.length, 2);
        assert.deepEqual(b.replies[1], {id: 1, result: "current"});
        assert.deepEqual(a.replies, []);
        assert.equal(timers.size, 0);
    """)


def test_bridge_failed_forward_cancels_timeout_and_reports_one_error():
    _run_bridge("""
        const a = client();
        max.outlet = async () => { throw Error("runtime unavailable"); };
        await a.send("request");
        assert.equal(a.replies.length, 1);
        assert.equal(a.replies[0].id, "request");
        assert.equal(a.replies[0].error.code, "max/bridge-forward-failed");
        assert.equal(timers.size, 0);
    """)


def test_bridge_returns_runtime_errors_for_failed_edits_and_saves():
    _run_bridge("""
        context.LiveAPI = function() {
            this.id = 42;
            this.type = "MaxDevice";
            this.get = () => null;
        };
        const a = client();
        async function run(type, params, code) {
            await a.send(0, type);
            const request = requests.pop();
            context.bridge_request_json(JSON.stringify({...request, params}));
            reply(responses.pop());
            const response = a.replies.pop();
            assert.equal(response.id, 0);
            assert.equal(response.status, "error");
            assert.equal(response.error.code, code);
        }
        await run("set_box_attrs", {box_id: "absent"}, "max/box-not-found");
        await run("save_device", {}, "max/save-requires-path");
        context.patcher.filepath = "Device.amxd";
        context.patcher.message = () => { throw Error("write failed"); };
        await run("save_device", {}, "max/bridge-runtime-failure");
        assert.equal(timers.size, 0);
    """)
