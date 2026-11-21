from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from nethack_llm import nethack_workspace


def _set_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("NETHACK_WORKSPACE_ROOT", str(workspace))
    importlib.reload(nethack_workspace)
    return workspace


def test_workspace_text_access_is_bounded_and_atomic(tmp_path, monkeypatch):
    workspace = _set_workspace(tmp_path, monkeypatch)
    (workspace / "GAME.md").write_text("public game guide\n")

    assert nethack_workspace.read_text("GAME.md") == "public game guide\n"
    nethack_workspace.write_text("memory/main.md", "first\n")
    nethack_workspace.append_text("memory/main.md", "second\n")
    assert (workspace / "memory/main.md").read_text() == "first\nsecond\n"
    assert not list((workspace / "memory").glob(".*.tmp"))


@pytest.mark.parametrize("path", [
    "/etc/passwd", "../outside", "nh.sh", "runtime/secret", ".git/config",
])
def test_workspace_rejects_unsafe_reads(tmp_path, monkeypatch, path):
    _set_workspace(tmp_path, monkeypatch)
    with pytest.raises(nethack_workspace.WorkspaceAccessError):
        nethack_workspace.read_text(path)


def test_workspace_rejects_writes_outside_episode_state(tmp_path, monkeypatch):
    _set_workspace(tmp_path, monkeypatch)
    with pytest.raises(nethack_workspace.WorkspaceAccessError, match="writes"):
        nethack_workspace.write_text("tools/generated.py", "pass\n")


def test_workspace_root_does_not_follow_later_environment_mutation(
    tmp_path, monkeypatch,
):
    workspace = _set_workspace(tmp_path, monkeypatch)
    (workspace / "GAME.md").write_text("bounded\n")
    monkeypatch.setenv("NETHACK_WORKSPACE_ROOT", "/")

    assert nethack_workspace.read_text("GAME.md") == "bounded\n"
    with pytest.raises(nethack_workspace.WorkspaceAccessError):
        nethack_workspace.read_text("etc/passwd")


def test_workspace_rejects_symlink_traversal(tmp_path, monkeypatch):
    workspace = _set_workspace(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "memory").symlink_to(outside, target_is_directory=True)
    with pytest.raises(nethack_workspace.WorkspaceAccessError, match="unsafe"):
        nethack_workspace.write_text("memory/main.md", "no\n")


def test_run_nh_passes_one_literal_argument_without_shell(tmp_path, monkeypatch):
    workspace = _set_workspace(tmp_path, monkeypatch)
    script = workspace / "nh.sh"
    script.write_text("#!/bin/sh\nprintf '%s' \"$1\"\n")
    script.chmod(0o700)

    command = "east; touch should-not-exist"
    assert nethack_workspace.run_nh(command) == command
    assert not (workspace / "should-not-exist").exists()


def test_run_nh_rejects_multiline_commands(tmp_path, monkeypatch):
    workspace = _set_workspace(tmp_path, monkeypatch)
    script = workspace / "nh.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o700)
    with pytest.raises(nethack_workspace.WorkspaceAccessError, match="one bounded line"):
        nethack_workspace.run_nh("east\nwest")
