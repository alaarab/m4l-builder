"""Stage device artifacts and roll back an interrupted installation."""

from __future__ import annotations

import errno
import json
import os
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def _publication_lock(folder: Path):
    """Serialize writers sharing sidecars, including builds of different devices."""
    # Neither lock survives process exit. Windows cannot flock a directory.
    if sys.platform == "win32":
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY

        def acquire() -> int:
            return os.open(folder / ".m4l-publish.lock", flags)
    else:
        import fcntl

        def acquire() -> int:
            fd = os.open(folder, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                # Some network volumes have no locks. Build there without one.
                if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOLCK):
                    os.close(fd)
                    raise
            except BaseException:
                os.close(fd)
                raise
            return fd

    for attempt in range(601):
        try:
            fd = acquire()
            break
        except (BlockingIOError, FileExistsError):
            if attempt == 600:
                raise TimeoutError(f"Timed out waiting to install files in {folder}") from None
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(fd)


def _relative_name(folder: Path, filename: str) -> Path:
    name = Path(filename)
    if (name.anchor or ".." in name.parts or name == Path(".")
            or name.parts[0].startswith(".m4l-build-")
            or not (folder / name).resolve().is_relative_to(folder.resolve())):
        raise ValueError(f"asset filename must stay inside the output directory: {name}")
    return name


def _rollback(staging: Path) -> None:
    """Undo installed files only. Repeating this after another crash is safe."""
    folder = staging.parent
    journal = staging / "pending.json"
    plan = json.loads(journal.read_bytes())
    if (plan.get("installation") != staging.name or not plan.get("files")
            or not all((staging / part).is_dir() and not (staging / part).is_symlink()
                       for part in ("old", "new"))):
        raise ValueError(f"Invalid installation journal at {journal}")
    for filename, existed in reversed(plan["files"]):
        name = _relative_name(folder, filename)
        if (staging / "new" / name).exists():
            continue  # never published
        dest = folder / name
        original = staging / "old" / _relative_name(staging / "old", filename)
        if existed:
            if original.exists():  # otherwise already restored
                os.replace(original, dest)
        else:
            dest.unlink(missing_ok=True)
    journal.unlink()


@contextmanager
def _installation(output_path):
    target = Path(output_path).absolute()
    folder = target.parent
    folder.mkdir(parents=True, exist_ok=True)
    with _publication_lock(folder):
        for journal in folder.glob(".m4l-build-*/pending.json"):
            if not journal.parent.is_symlink() and not journal.is_symlink():
                _rollback(journal.parent)
                shutil.rmtree(journal.parent)
        yield target


def write_artifacts(output_path, data: bytes, *, assets=(), verify=None, overwrite=True) -> int:
    """Recover any interrupted installation, then install sidecars before the binary."""
    with _installation(output_path) as target:
        return _install(target, data, assets=assets, verify=verify, overwrite=overwrite)


def _install(target: Path, data: bytes, *, assets=(), verify=None, overwrite=True) -> int:
    """Publish under the directory lock, retaining originals until success."""
    staging = Path(tempfile.mkdtemp(prefix=".m4l-build-", dir=target.parent))
    fresh, backup = staging / "new", staging / "old"
    journal = staging / "pending.json"
    names = []
    try:
        fresh.mkdir()
        backup.mkdir()
        for asset in assets:
            name = _relative_name(target.parent, asset.filename)
            if name == Path(target.name) or name in names:
                raise ValueError(f"duplicate output filename: {name}")
            (fresh / name).parent.mkdir(parents=True, exist_ok=True)
            asset.write_to(str(fresh))
            names.append(name)
        (fresh / target.name).write_bytes(data)
        names.append(Path(target.name))
        if verify is not None:
            verify(fresh / target.name)
        entries = []
        for name in names:
            dest = target.parent / name
            existed = dest.exists()
            entries.append((str(name), existed))
            if existed:
                if not overwrite:
                    raise FileExistsError(f"{dest} already exists (pass --force to overwrite)")
                (backup / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, backup / name)
        # Make the full rollback plan visible before the first replacement.
        plan = {"installation": staging.name, "files": entries}
        (staging / "plan").write_text(json.dumps(plan), encoding="utf-8")
        os.replace(staging / "plan", journal)
        try:
            for name in names:
                dest = target.parent / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(fresh / name, dest)
            journal.unlink()
        except BaseException:
            try:
                _rollback(staging)
            except OSError as exc:
                raise OSError(f"Artifact rollback failed; originals retained at {backup}") from exc
            raise
    finally:
        if not journal.exists():
            shutil.rmtree(staging)
    return len(data)
