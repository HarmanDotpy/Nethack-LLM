from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
from typing import Any

def _copy_regular_tree(source: Path, destination: Path) -> None:
    if source.is_symlink() or not source.is_dir():
        raise RuntimeError(f"unsafe recovery tree: {source}")
    destination.mkdir(parents=True, mode=0o700)
    for path in sorted(source.rglob("*")):
        if path.is_symlink():
            raise RuntimeError(f"recovery tree contains symlink: {path}")
        relative = path.relative_to(source)
        target = destination / relative
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
        elif path.is_file():
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copy2(path, target)
        else:
            raise RuntimeError(f"recovery tree contains special file: {path}")
    for path in sorted(
        (item for item in source.rglob("*") if item.is_dir()),
        key=lambda item: len(item.parts), reverse=True,
    ):
        shutil.copystat(path, destination / path.relative_to(source))
    shutil.copystat(source, destination)

def _prepare_runtime_trees(
    output: Path, recovery_source: Path | None,
) -> tuple[Path, dict[str, str], dict[str, str]]:
    runtime = output / "runtime"
    runtime.mkdir(mode=0o700)
    source_hashes: dict[str, str] = {}
    copied_hashes: dict[str, str] = {}
    for name in ("home", "codex_home", "claude_config"):
        target = runtime / name
        source = recovery_source / "runtime" / name if recovery_source is not None else None
        if source is not None:
            if source.is_symlink() or not source.is_dir():
                raise RuntimeError(f"recovery source lacks safe runtime tree: {name}")
            source_sha = _regular_tree_sha256(source)
            _copy_regular_tree(source, target)
            copied_sha = _regular_tree_sha256(target)
            if copied_sha != source_sha:
                raise RuntimeError(f"recovered runtime tree differs: {name}")
            source_hashes[name] = source_sha
            copied_hashes[name] = copied_sha
        else:
            target.mkdir(mode=0o700)
    return runtime, source_hashes, copied_hashes

def _regular_tree_sha256(root: Path) -> str:
    """Hash names, modes, and contents of a regular-file-only tree."""

    if root.is_symlink() or not root.is_dir():
        raise RuntimeError(f"unsafe tree for hashing: {root}")
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise RuntimeError(f"tree contains symlink: {path}")
        relative = path.relative_to(root).as_posix().encode()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update((path.stat().st_mode & 0o777).to_bytes(4, "big"))
        if path.is_dir():
            digest.update(b"D")
        elif path.is_file():
            digest.update(b"F")
            digest.update(path.stat().st_size.to_bytes(8, "big"))
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        else:
            raise RuntimeError(f"tree contains special file: {path}")
    return digest.hexdigest()
