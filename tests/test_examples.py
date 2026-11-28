"""Smoke tests: every shipped example builds a valid .amxd device.

Keeps the examples from bit-rotting as the API evolves.
"""

import importlib.util
from pathlib import Path

import pytest

from m4l_builder import Device

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"
EXAMPLE_SCRIPTS = sorted(EXAMPLES_DIR.glob("[0-9]*.py"))


def _load(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_examples_exist():
    assert EXAMPLE_SCRIPTS, "expected runnable example scripts in examples/"


@pytest.mark.parametrize("path", EXAMPLE_SCRIPTS, ids=lambda p: p.name)
def test_example_builds_valid_amxd(path):
    module = _load(path)
    assert hasattr(module, "build"), f"{path.name} must define build()"
    output = module.build()
    data = Path(output).read_bytes()
    assert data[:4] == b"ampf", f"{path.name} did not produce a valid .amxd"


def test_simple_synth_normalizes_velocity_before_the_envelope(tmp_path, monkeypatch):
    module = _load(EXAMPLES_DIR / "06_simple_synth.py")
    monkeypatch.setattr(module, "OUT_DIR", tmp_path)
    device = Device.from_amxd(module.build())
    boxes = {entry["box"]["id"]: entry["box"] for entry in device.boxes}
    notein = next(box["id"] for box in boxes.values() if box.get("text") == "notein")
    envelope = next(
        box["id"] for box in boxes.values() if box.get("text", "").startswith("adsr~ ")
    )
    lines = [entry["patchline"] for entry in device.lines]
    sources = [line["source"] for line in lines if line["destination"] == [envelope, 0]]

    [[normalizer, outlet]] = sources
    assert boxes[normalizer]["text"] == "/ 127."
    assert outlet == 0
    assert any(
        line["source"] == [notein, 1] and line["destination"] == [normalizer, 0]
        for line in lines
    )
