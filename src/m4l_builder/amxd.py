"""AMXD serialization and deserialization helpers."""

from __future__ import annotations

import copy
import struct
import warnings
from dataclasses import replace
from pathlib import Path

from .artifact_io import _install, _installation, _relative_name
from .constants import DEVICE_TYPE_CODES
from .container import build_amxd
from .patcher import build_patcher
from .validation import BuildValidationError, format_validation_issues


def _parameter_banks_payload(device) -> dict[str, dict]:
    # Live/Push expect each bank's `parameters` to be a FLAT 8-slot list of param
    # LONGNAME strings, positioned by slot, with "-" placeholders for empty slots.
    # Emitting a list-of-dicts {index,name,visible} silently broke Push banks on every
    # multi-param device. parameter_longname == ParameterSpec.name here.
    banks: dict[str, dict] = {}
    for varname, (bank, position) in device._param_banks.items():
        bank_key = str(bank)
        if bank_key not in banks:
            banks[bank_key] = {
                "index": bank,
                "name": device._param_bank_names.get(bank, ""),
                "parameters": ["-"] * 8,
            }
        if 0 <= position < 8:
            spec = device.parameter(varname)
            longname = getattr(spec, "name", None) or varname
            banks[bank_key]["parameters"][position] = longname
    return banks


# Wiring-integrity rules enforced on every build (policy None). Max drops
# patchlines to unknown box ids silently at load ("patchcord source not
# found: deleting") -> dead controls with no build error; these rules have
# zero false positives, so they are always errors.
WIRING_INTEGRITY_CODES = frozenset(
    {
        "duplicate-box-id",
        "unknown-source",
        "unknown-destination",
        "outlet-index-out-of-range",
        "inlet-index-out-of-range",
        "selector-initial-out-of-range",
        # Live-proven UI bug classes (Interaction arc): a visible live.text
        # with parameter_enable=0 never receives clicks; an interactive
        # control past the device edge (below the parking band) is
        # unreachable. Both shipped as real bugs — gate every build.
        "dead-live-text",
        "stranded-control",
    }
)


def collect_build_issues(device) -> list:
    """Collect the same build checks regardless of their reporting policy."""
    from .box_lint import lint_boxes, lint_boxes_with_args
    from .jsui_coverage import jsui_coverage_issues
    from .validation import ValidationIssue

    issues = list(device.lint(device_type=device.device_type))
    issues.extend(
        ValidationIssue(code="box-declaration-mismatch", message=msg, severity="error")
        for msg in lint_boxes(device.boxes)
    )
    # Advisory, never blocking. An argument-carrying box can only be checked on
    # outlet SHORTFALL, and the fleet's existing instances sit in a protected
    # device (Shard) and a SHA-pinned verification candidate (Foundry) whose
    # source must not change to satisfy a lint. Deliberately kept out of
    # default_codes so it reports without failing a build.
    issues.extend(
        ValidationIssue(code="box-outlets-under-declared", message=msg,
                        severity="warning")
        for msg in lint_boxes_with_args(device.boxes)
    )
    scripts = {
        asset.filename: {"content": (
            asset.content.decode(asset.encoding)
            if isinstance(asset.content, bytes) else asset.content
        )}
        for asset in device.assets() if asset.filename.endswith(".js")
    }
    issues.extend(
        ValidationIssue(
            code="jsui-handler-missing", severity="error",
            message=(f"{dest} (jsui/v8ui): message {sel!r} is routed in from {src}, "
                     f"but its script defines neither {sel}() nor anything()"),
        )
        for dest, sel, src in jsui_coverage_issues(device.boxes, device.lines, scripts)
    )
    return issues


def apply_validation_policy(device, policy) -> None:
    """Apply build validation semantics to a device-like object.

    policy None (default): enforce wiring-integrity rules only.
    policy False: skip all validation (explicit escape hatch).
    policy "warn"/"error": full lint with the chosen severity behavior.
    """
    if policy is False:
        return
    if policy not in {None, "warn", "error"}:
        raise ValueError("validate must be one of None, False, 'warn', or 'error'")
    issues = collect_build_issues(device)
    if policy is None:
        default_codes = WIRING_INTEGRITY_CODES | {
            "setwidth-mismatch", "expr-ternary", "box-declaration-mismatch",
            "jsui-handler-missing",
        }
        blocking = [issue for issue in issues if issue.code in default_codes]
        if blocking:
            raise BuildValidationError(blocking)
        return
    if not issues:
        return

    error_issues = [issue for issue in issues if issue.severity == "error"]
    warning_issues = [issue for issue in issues if issue.severity != "error"]

    if policy == "warn":
        warnings.warn(format_validation_issues(issues), stacklevel=3)
        return

    if error_issues:
        raise BuildValidationError(error_issues, warnings=warning_issues)
    if warning_issues:
        warnings.warn(format_validation_issues(warning_issues), stacklevel=3)


def device_to_patcher(device, *, profile=None) -> dict:
    """Serialize a device-like authoring object into a patcher dict."""
    effective_profile = profile or device.profile
    patcher = build_patcher(
        device.boxes,
        device.lines,
        name=device.name,
        width=device.width,
        height=device.height,
        device_type=device.device_type,
        latency=int(getattr(device, "latency", 0)),
        is_mpe=bool(getattr(device, "is_mpe", False)),
        profile=effective_profile,
    )
    patcher["patcher"]["dependency_cache"] = [
        asset.dependency_entry() for asset in device.assets() if asset.category != "frozen"
    ]
    if device._param_banks:
        patcher["patcher"]["parameters"]["parameterbanks"] = _parameter_banks_payload(device)
    return patcher


def device_to_bytes(device, *, validate=None) -> bytes:
    """Build an AMXD binary for a device-like authoring object."""
    if any(a.category == "frozen" for a in device.assets()):
        raise ValueError("A frozen native external requires freeze=True")
    patcher = prepare_device_patcher(device, validate=validate)
    return build_amxd(patcher, DEVICE_TYPE_CODES[device.device_type])


def _assert_sidecars_registered(device, patcher) -> None:
    """Fail the build if a jsui/v8ui box references a sidecar .js that is NOT a
    registered asset.

    Such a reference ships a device whose jsui loads NO code: every message sent
    to it errors ``js: no function X`` in the Max console (a real shipped bug --
    the raw ``ui.jsui`` factory only sets ``filename`` and does NOT register the
    code, unlike ``device.add_v8ui``). Our JSON tests never caught it because the
    structure was valid; the *asset* was simply absent. This guard closes that gap
    for every device (main patcher + all subpatchers, walked recursively).
    """
    registered = {a.filename for a in device.assets()}
    referenced = set()

    def walk(node):
        if isinstance(node, dict):
            box = node.get("box", node)
            if isinstance(box, dict) and box.get("maxclass") in ("jsui", "v8ui"):
                fn = box.get("filename")
                if isinstance(fn, str) and fn.endswith(".js"):
                    referenced.add(fn)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(patcher)
    missing = sorted(referenced - registered)
    if missing:
        raise ValueError(
            "jsui/v8ui sidecar(s) referenced but NOT registered as assets -- they "
            "will ship MISSING, so the jsui loads no code and every message errors "
            "'js: no function ...' in Max. Register the code (device.add_v8ui, or "
            "device.register_asset(name, code, asset_type='TEXT', category='js')): "
            + ", ".join(missing)
        )


def prepare_device_patcher(device, *, validate=None) -> dict:
    """Validate graph and required scripts for every serialization path."""
    apply_validation_policy(device, validate)
    patcher = device_to_patcher(device)
    _assert_sidecars_registered(device, patcher)
    return patcher


def _rename_scripts(patcher: dict, names: dict[str, str]) -> None:
    for dep in patcher.get("dependency_cache", []):
        if dep.get("name") in names:
            dep["name"] = names[dep["name"]]
    for entry in patcher.get("boxes", []):
        box = entry.get("box", entry)
        if box.get("maxclass") in ("jsui", "v8ui") and box.get("filename") in names:
            box["filename"] = names[box["filename"]]
        if isinstance(box.get("patcher"), dict):
            _rename_scripts(box["patcher"], names)


def build_device(device, output_path: str, *, validate=None) -> int:
    """Keep generated script names unless another device uses different code."""
    patcher = prepare_device_patcher(device, validate=validate)
    return _publish_device(output_path, patcher, DEVICE_TYPE_CODES[device.device_type],
                           list(device._build_assets()))


def _used_by_another_device(target: Path, script: str) -> bool:
    """Whether a loose device beside ``target`` lists ``script`` as a dependency."""
    from .freeze import _patcher_dict_from_payload, _read_amxd

    for sibling in target.parent.iterdir():
        if sibling == target or sibling.suffix.lower() != ".amxd" or not sibling.is_file():
            continue
        try:
            _, payload, frozen = _read_amxd(str(sibling))
            cache = [] if frozen else (
                _patcher_dict_from_payload(payload)["patcher"].get("dependency_cache") or [])
            if any(isinstance(dep, dict) and dep.get("name") == script for dep in cache):
                return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError, struct.error):
            continue  # unrelated or damaged files can't claim a script
    return False


def _publish_device(output_path, patcher: dict, type_code: bytes, assets: list) -> int:
    with _installation(output_path) as target:
        renamed = {}
        for i, asset in enumerate(assets):
            if not asset.fallback_filename:
                continue
            path = target.parent / _relative_name(target.parent, asset.filename)
            content = asset.content
            data = content.encode(asset.encoding) if isinstance(content, str) else content
            # Editing a device's own script keeps its name; only a script another
            # device still loads forces a new one.
            if (path.is_file() and path.read_bytes() != data
                    and _used_by_another_device(target, asset.filename)):
                fallback = target.parent / _relative_name(target.parent, asset.fallback_filename)
                if fallback.exists() and fallback.read_bytes() != data:
                    raise FileExistsError(f"Conflicting display script: {fallback}")
                renamed[asset.filename] = asset.fallback_filename
                assets[i] = replace(asset, filename=asset.fallback_filename)
        if renamed:
            patcher = copy.deepcopy(patcher)
            _rename_scripts(patcher["patcher"], renamed)
        data = build_amxd(patcher, type_code)
        return _install(target, data, assets=assets)


def device_from_amxd(path: str):
    """Parse an AMXD file back into a Device instance."""
    from .device import (
        AudioEffect,
        Device,
        Instrument,
        MidiEffect,
        MidiGenerator,
        MidiTransformation,
    )
    from .freeze import footer_type_for
    from .importer import _read_device

    source = _read_device(path, editing=True)
    device_type = source.device_type
    patcher = source.patcher
    width, height = source.width, source.height

    subclass_map = {
        "audio_effect": AudioEffect,
        "instrument": Instrument,
        "midi_effect": MidiEffect,
        "note_transformation": MidiTransformation,
        "note_generator": MidiGenerator,
    }
    klass = subclass_map.get(device_type, Device)

    if klass is Device:
        device = Device("Untitled", width, height, device_type=device_type)
    else:
        device = klass("Untitled", width, height)

    if klass is AudioEffect:
        device.boxes.clear()
        device.lines.clear()
        device._assets.clear()
        device._parameter_specs.clear()
        device._box_parameters.clear()
        device._reserved_ids.clear()

    device.latency = patcher.get("latency", 0)
    device.is_mpe = bool(patcher.get("is_mpe"))
    types = source.asset_types
    native_members = source.native_members
    for filename, content in source.assets.items():
        category = "js" if filename.endswith(".js") else "support"
        device.register_asset(filename, content,
                              asset_type=types.get(filename) or footer_type_for(filename),
                              category="frozen" if filename in native_members else category)
    if source.missing or source.unsafe:
        warnings.warn("Unable to restore dependencies: "
                      + ", ".join(source.missing + source.unsafe), stacklevel=2)

    for box in patcher.get("boxes", []):
        device.add_box(box)
    for line in patcher.get("lines", []):
        device.lines.append(line)
    for bank_key, bank_data in patcher.get("parameters", {}).get("parameterbanks", {}).items():
        bank_index = int(bank_key)
        bank_name = bank_data.get("name") or None
        if bank_name is not None:
            device.set_parameter_bank_name(bank_index, bank_name)
        for position, entry in enumerate(bank_data.get("parameters", [])):
            if isinstance(entry, dict):
                # Legacy emitter shape {index,name,visible} — still readable.
                name = entry.get("name")
                if name is None:
                    continue
                device.assign_parameter_bank(
                    name,
                    bank=bank_index,
                    position=entry.get("index", position),
                    bank_name=bank_name,
                )
                spec = device.parameter(name)
                if spec is not None and "visible" in entry:
                    spec.visible = int(entry.get("visible", 1))
            else:
                # Correct Live shape: flat 8-slot longname list, "-" = empty slot.
                if not entry or entry == "-":
                    continue
                device.assign_parameter_bank(
                    entry,
                    bank=bank_index,
                    position=position,
                    bank_name=bank_name,
                )

    return device
