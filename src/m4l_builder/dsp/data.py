"""Data storage and scripting."""

from __future__ import annotations

from ..gen_patcher import embed_gendsp
from ..objects import newobj, patchline


def cv_recorder(id_prefix: str, buffer_size: int = 4410) -> tuple:
    """Record and playback CV to a table object.

    Uses record~ and play~ for CV storage/retrieval.
    Wire CV into {prefix}_rec inlet 0, trigger record via {prefix}_rec inlet 1.
    Trigger playback via {prefix}_play inlet 0.
    Output from {prefix}_play outlet 0.
    """
    p = id_prefix
    boxes = [
        newobj(f"{p}_table", f"buffer~ {p}_cv_buf {buffer_size}",
               numinlets=1, numoutlets=2, outlettype=["float", "bang"],
               patching_rect=[30, 30, 160, 20]),
        newobj(f"{p}_rec", f"record~ {p}_cv_buf",
               numinlets=2, numoutlets=1, outlettype=["bang"],
               patching_rect=[30, 70, 120, 20]),
        newobj(f"{p}_play", f"play~ {p}_cv_buf",
               numinlets=2, numoutlets=1, outlettype=["signal"],
               patching_rect=[30, 110, 120, 20]),
    ]
    return (boxes, [])


def loadbang(id_prefix: str) -> tuple:
    """Create a loadbang object that fires a bang on device load.

    Output from {prefix}_loadbang outlet 0.
    """
    boxes = [
        newobj(f"{id_prefix}_loadbang", "loadbang",
               patching_rect=[30, 30, 60, 20]),
    ]
    return (boxes, [])


def coll_store(id_prefix: str, name: str) -> tuple:
    """Create a coll object for indexed data storage.

    Wire messages into {prefix}_coll inlet 0.
    Data and addresses come from {prefix}_coll outlets 0 and 1.
    """
    boxes = [
        newobj(f"{id_prefix}_coll", f"coll {name}",
               numinlets=1, numoutlets=4, outlettype=["", "", "", ""],
               patching_rect=[30, 30, 80, 20]),
    ]
    return (boxes, [])


def dict_store(id_prefix: str, name: str) -> tuple:
    """Create a dict object for key-value data storage.

    Wire messages into {prefix}_dict inlet 0.
    The dictionary reference comes from {prefix}_dict outlet 0.
    """
    boxes = [
        newobj(f"{id_prefix}_dict", f"dict {name}",
               numinlets=2, numoutlets=5, outlettype=["dictionary", "", "", "", ""],
               patching_rect=[30, 30, 80, 20]),
    ]
    return (boxes, [])


def pattr_system(id_prefix: str) -> tuple:
    """Create an autopattr + pattrstorage pair for parameter save/recall.

    autopattr collects all named UI objects automatically.
    pattrstorage saves and recalls their states as presets.

    Wire preset index into {prefix}_pattrstorage inlet 0.
    """
    p = id_prefix
    boxes = [
        newobj(f"{p}_autopattr", "autopattr",
               patching_rect=[30, 30, 60, 20]),
        newobj(f"{p}_pattrstorage", f"pattrstorage {p}_storage",
               numinlets=2, numoutlets=2, outlettype=["", ""],
               patching_rect=[30, 70, 160, 20]),
    ]
    lines = [
        patchline(f"{p}_autopattr", 0, f"{p}_pattrstorage", 0),
    ]
    return (boxes, lines)


def gen_codebox(id_prefix: str, gen_code: str, numinlets: int = 1,
                numoutlets: int = 1, outlettype: list | None = None) -> tuple:
    """Create a gen~ object with embedded codebox code.

    Max runs the codebox in the embedded Gen patcher. The outer code
    attribute remains available to callers that inspect the original source.

    Wire audio into {prefix}_gen inlet 0.
    Output from {prefix}_gen outlets 0..N.
    """
    if numoutlets < 1:
        raise ValueError(
            f"gen_codebox numoutlets must be >= 1 (gen~ needs an outlet), got {numoutlets}"
        )
    if numinlets < 0:
        raise ValueError(f"gen_codebox numinlets must be >= 0, got {numinlets}")
    if outlettype is None:
        outlettype = ["signal"] * numoutlets
    box = embed_gendsp(gen_code, numinlets, numoutlets, box_id=f"{id_prefix}_gen",
                       patching_rect=[30, 30, 120, 20], lint=False)
    box["box"]["numinlets"] = numinlets
    box["box"]["outlettype"] = outlettype
    box["box"]["code"] = gen_code
    return ([box], [])
