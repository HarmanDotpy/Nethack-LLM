"""Bounded workspace and NetHack access for generated episode tools."""

from __future__ import annotations

import os as _os
from pathlib import Path as _Path, PurePosixPath as _PurePosixPath
import subprocess as _subprocess
from typing import Final


__all__ = (
    "WorkspaceAccessError", "append_text", "read_text", "run_nh", "write_text",
)


MAX_TEXT_BYTES: Final = 1024 * 1024
MAX_COMMAND_CHARS: Final = 4096
WRITE_ROOTS: Final = frozenset({"memory", "scratch"})
PROTECTED_PARTS: Final = frozenset({
    ".git", ".runtime", "codex_home", "claude_config", "runtime",
})
PROTECTED_FILES: Final = frozenset({"nh.sh", "nethack_workspace.py"})


class WorkspaceAccessError(ValueError):
    """A generated tool requested access outside its episode capability."""


def _configured_workspace_root() -> _Path:
    raw = _os.environ.get("NETHACK_WORKSPACE_ROOT")
    root = _Path(raw) if raw else _Path.cwd()
    root = root.resolve(strict=True)
    if not root.is_dir() or root.is_symlink():
        raise WorkspaceAccessError("workspace root is missing or unsafe")
    return root


_WORKSPACE_ROOT: Final = _configured_workspace_root()


def _relative_path(value: str) -> _PurePosixPath:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise WorkspaceAccessError("path must be a nonempty text value")
    relative = _PurePosixPath(value)
    if relative.is_absolute() or "." in relative.parts or ".." in relative.parts:
        raise WorkspaceAccessError("path must be normalized and workspace-relative")
    if set(relative.parts).intersection(PROTECTED_PARTS):
        raise WorkspaceAccessError("path targets protected runtime state")
    if relative.as_posix() in PROTECTED_FILES:
        raise WorkspaceAccessError("path targets a protected host file")
    return relative


def _resolve(
    value: str, *, for_write: bool, workspace_root: _Path = _WORKSPACE_ROOT,
) -> _Path:
    root = workspace_root
    relative = _relative_path(value)
    if for_write and relative.parts[0] not in WRITE_ROOTS:
        raise WorkspaceAccessError("writes are limited to memory/ and scratch/")
    candidate = root.joinpath(*relative.parts)
    current = root
    for part in relative.parts[:-1]:
        current /= part
        if current.exists() and (current.is_symlink() or not current.is_dir()):
            raise WorkspaceAccessError("path traverses an unsafe component")
    if candidate.exists() and candidate.is_symlink():
        raise WorkspaceAccessError("symlink targets are forbidden")
    return candidate


def read_text(relative_path: str) -> str:
    """Read one bounded UTF-8 regular file beneath the episode workspace."""

    path = _resolve(relative_path, for_write=False)
    if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
        raise WorkspaceAccessError("read target must be a unique regular file")
    if path.stat().st_size > MAX_TEXT_BYTES:
        raise WorkspaceAccessError("read target exceeds the text size limit")
    return path.read_text(encoding="utf-8")


def _write(relative_path: str, text: str, *, append: bool) -> None:
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise WorkspaceAccessError("text exceeds the size limit")
    path = _resolve(relative_path, for_write=True)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if append:
        prior = "" if not path.exists() else read_text(relative_path)
        text = prior + text
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            raise WorkspaceAccessError("appended text exceeds the size limit")
    temporary = path.with_name(f".{path.name}.{_os.getpid()}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            _os.fchmod(handle.fileno(), 0o600)
            handle.write(text)
            handle.flush()
            _os.fsync(handle.fileno())
        _os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_text(relative_path: str, text: str) -> None:
    """Atomically replace an episode-local memory or scratch text file."""

    _write(relative_path, text, append=False)


def append_text(relative_path: str, text: str) -> None:
    """Atomically append to an episode-local memory or scratch text file."""

    _write(relative_path, text, append=True)


def run_nh(command: str) -> str:
    """Invoke the host-created ``nh.sh`` with one exact command argument."""

    if (
        not isinstance(command, str)
        or not command
        or len(command) > MAX_COMMAND_CHARS
        or "\x00" in command
        or "\n" in command
        or "\r" in command
    ):
        raise WorkspaceAccessError("NetHack command must be one bounded line")
    workspace_root = _WORKSPACE_ROOT
    script = workspace_root / "nh.sh"
    if not script.is_file() or script.is_symlink() or script.stat().st_nlink != 1:
        raise WorkspaceAccessError("host NetHack interface is missing or unsafe")
    result = _subprocess.run(
        [str(script), command],
        cwd=workspace_root,
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()[:4096]
        raise RuntimeError(f"nh.sh exited {result.returncode}: {detail}")
    if len(result.stdout.encode("utf-8")) > MAX_TEXT_BYTES:
        raise WorkspaceAccessError("NetHack response exceeds the text size limit")
    return result.stdout
