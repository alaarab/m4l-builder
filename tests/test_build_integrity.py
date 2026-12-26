"""Exercise the public build paths with defects that once slipped through."""

import os

import pytest

from m4l_builder import AudioEffect
from m4l_builder.assets import Asset
from m4l_builder.ui import v8ui
from m4l_builder.validation import BuildValidationError

JS = """mgraphics.init();
mgraphics.relative_coords = 0;
mgraphics.autofill = 0;
function paint() {}
function bang() { mgraphics.redraw(); }
"""


def bad_handler(*, nested=False):
    device = AudioEffect("Handler", 200, 120)
    device.add_v8ui("view", [0, 0, 180, 100], js_code=JS)
    device.add_newobj("send", "prepend missing_handler", numinlets=1, numoutlets=1)
    device.add_line("send", 0, "view", 0)
    if nested:
        boxes, lines = device.boxes[2:], device.lines[:]
        device.boxes = device.boxes[:2]
        device.lines = []
        device.add_box({"box": {"id": "nested", "maxclass": "newobj", "text": "p nested",
                                "numinlets": 0, "numoutlets": 0,
                                "patcher": {"boxes": boxes, "lines": lines}}})
    return device


@pytest.mark.parametrize("policy", [None, "error"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("frozen", [False, True])
def test_real_registered_js_missing_handler_is_rejected(policy, nested, frozen):
    with pytest.raises(BuildValidationError, match="missing_handler"):
        bad_handler(nested=nested).to_bytes(validate=policy, freeze=frozen)


def test_warn_reports_handler_issues_without_rejecting():
    with pytest.warns(UserWarning, match="missing_handler"):
        bad_handler().to_bytes(validate="warn")


@pytest.mark.parametrize("policy", [None, "error"])
def test_object_declarations_checked_in_both_policies(policy):
    device = AudioEffect("Arity", 200, 120)
    device.add_newobj("init", "live.thisdevice", numinlets=1, numoutlets=2,
                      outlettype=["bang", "int"])
    with pytest.raises(BuildValidationError, match="box-declaration-mismatch"):
        device.to_bytes(validate=policy)


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("write", [False, True])
def test_missing_scripts_rejected_by_every_output_path(tmp_path, frozen, write):
    device = AudioEffect("Missing", 200, 120)
    device.add_box(v8ui("view", [0, 0, 100, 100], js_filename="missing.js"))
    with pytest.raises(ValueError, match="NOT registered"):
        if write:
            device.build(str(tmp_path / "Missing.amxd"), freeze=frozen)
        else:
            device.to_bytes(freeze=frozen)
    assert not list(tmp_path.iterdir())


def test_failed_asset_stage_leaves_existing_installation_intact(tmp_path, monkeypatch):
    device = AudioEffect("Original", 200, 120)
    device.register_asset("script.js", "original")
    dest = tmp_path / "Original.amxd"
    device.build(str(dest))
    original = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    device.name = "Replacement"
    device.register_asset("script.js", "changed")

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(Asset, "write_to", fail)
    with pytest.raises(OSError, match="disk full"):
        device.build(str(dest))
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == original


def test_failed_commit_restores_old_assets_and_removes_new_ones(tmp_path, monkeypatch):
    device = AudioEffect("Original", 200, 120)
    device.register_asset("script.js", "original")
    dest = tmp_path / "Original.amxd"
    device.build(str(dest))
    original = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    device.name = "Replacement"
    device.register_asset("script.js", "changed")
    device.register_asset("new.js", "new")
    replace = os.replace

    def fail_binary_commit(src, target):
        if target == dest:
            raise OSError("binary replacement failed")
        replace(src, target)

    monkeypatch.setattr(os, "replace", fail_binary_commit)
    with pytest.raises(OSError, match="replacement failed"):
        device.build(str(dest))
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == original


def test_interrupted_install_recovers_before_the_next_publication(tmp_path):
    import subprocess
    import sys

    from m4l_builder.artifact_io import write_artifacts

    target = tmp_path / "device.amxd"
    write_artifacts(target, b"old", assets=[Asset("shared.js", b"original")])
    crash = """
import os, sys
from pathlib import Path
from m4l_builder.artifact_io import write_artifacts
from m4l_builder.assets import Asset

target = Path(sys.argv[1])
replace = os.replace
def interrupt(src, dest):
    if dest == target:
        os._exit(17)
    replace(src, dest)
os.replace = interrupt
write_artifacts(target, b"new", assets=[Asset("shared.js", b"changed"), Asset("extra", b"")])
"""
    result = subprocess.run([sys.executable, "-c", crash, str(target)], timeout=10)
    assert result.returncode == 17
    assert (tmp_path / "shared.js").read_bytes() == b"changed"
    write_artifacts(tmp_path / "next.amxd", b"next")
    assert target.read_bytes() == b"old"
    assert (tmp_path / "shared.js").read_bytes() == b"original"
    assert not (tmp_path / "extra").exists()
    assert not list(tmp_path.glob(".m4l-build-*"))


def test_overlapping_installations_do_not_mix_sidecars(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from m4l_builder.artifact_io import write_artifacts

    target = tmp_path / "device.amxd"
    first_ready, second_started, second_done = Event(), Event(), Event()
    replace = os.replace

    def pause_first(src, dest):
        if dest == target and src.read_bytes() == b"first":
            first_ready.set()
            assert second_started.wait(3)
            second_done.wait(0.2)  # a competing writer can only finish without the lock
        replace(src, dest)

    def publish(data):
        if data == b"second":
            second_started.set()
        write_artifacts(target, data, assets=[Asset("shared.js", data)])
        if data == b"second":
            second_done.set()

    monkeypatch.setattr(os, "replace", pause_first)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(publish, b"first")
        assert first_ready.wait(3)
        second = pool.submit(publish, b"second")
        first.result(timeout=5)
        second.result(timeout=5)
    assert target.read_bytes() == (tmp_path / "shared.js").read_bytes() == b"second"


@pytest.mark.parametrize("add", ["add_jsui", "add_v8ui"])
def test_generated_scripts_do_not_overwrite_another_device(tmp_path, add):
    from m4l_builder.importer import read_device

    for name in ("One", "Two"):
        device = AudioEffect(name, 200, 120)
        getattr(device, add)("display", [0, 0, 80, 80], js_code=JS + "// " + name)
        device.build(tmp_path / f"{name}.amxd")
    for name in ("One", "Two"):
        source = read_device(tmp_path / f"{name}.amxd")
        filename = source.patcher["boxes"][-1]["box"]["filename"]
        assert source.assets == {filename: (JS + "// " + name).encode()}
    assert filename.startswith("display_")


def test_editing_a_devices_own_script_keeps_its_name(tmp_path):
    for version in ("first", "second"):
        device = AudioEffect("One", 200, 120)
        device.add_jsui("display", [0, 0, 80, 80], js_code=JS + "// " + version)
        device.build(tmp_path / "One.amxd")
    assert {p.name for p in tmp_path.iterdir()} == {"One.amxd", "display.js"}
    assert (tmp_path / "display.js").read_text().endswith("// second")


def test_a_volume_without_locks_can_still_be_built_to(tmp_path, monkeypatch):
    import errno

    fcntl = pytest.importorskip("fcntl")

    def unsupported(*_):
        raise OSError(errno.ENOTSUP, "locks not supported")

    monkeypatch.setattr(fcntl, "flock", unsupported)
    AudioEffect("One", 200, 120).build(tmp_path / "One.amxd")
    assert [p.name for p in tmp_path.iterdir()] == ["One.amxd"]
