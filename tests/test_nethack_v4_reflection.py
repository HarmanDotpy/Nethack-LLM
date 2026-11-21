from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from nethack_llm import nethack_v4_reflection
from nethack_llm.nethack_v3_protocol import initialize_registries
from nethack_llm.nethack_v4_agent import base_instructions
from nethack_llm.nethack_v4_campaign import _validate_reflection_boundary


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _write_clean_permission_audit(workspace: Path, attempt: int) -> None:
    _write_json(
        workspace.parent / f"permission_audit_attempt_{attempt:02d}.json",
        {"violations": []},
    )


def test_detached_attempt_agents_matches_only_exact_agent_workspace(
    tmp_path: Path,
) -> None:
    proc = tmp_path / "proc"
    workspace = tmp_path / "attempt_001" / "workspace"
    workspace.mkdir(parents=True)

    def fake_process(
        pid: int, argv: list[str], cgroup: str, *, owner: int | None = None,
    ) -> None:
        process = proc / str(pid)
        process.mkdir(parents=True)
        (process / "cmdline").write_bytes(
            b"\0".join(value.encode() for value in argv) + b"\0"
        )
        (process / "cgroup").write_text(cgroup, encoding="utf-8")
        if owner is not None:
            process.chown(owner)

    uid = (proc.parent.stat().st_uid)
    fake_process(
        101, ["/usr/local/bin/claude", "--add-dir", str(workspace)],
        "0::/user.slice/run-p101-i202.scope\n",
    )
    fake_process(
        102, ["/usr/local/bin/codex", "-C", str(workspace), "exec"],
        "0::/user.slice/run-p102-i203.scope\n",
    )
    fake_process(
        103, ["/usr/local/bin/claude", "--add-dir", str(tmp_path / "other")],
        "0::/user.slice/run-p103-i204.scope\n",
    )
    fake_process(
        104, ["/usr/bin/python3", "worker.py", str(workspace)],
        "0::/user.slice/run-p104-i205.scope\n",
    )

    assert nethack_v4_reflection._detached_attempt_agents(
        workspace, proc_root=proc, uid=uid,
    ) == [
        (101, "run-p101-i202.scope"),
        (102, "run-p102-i203.scope"),
    ]


def test_claude_reflection_command_uses_bypass_without_changing_actor_command(
    tmp_path: Path,
) -> None:
    args = argparse.Namespace(
        transport="claude", agent_executable="/usr/local/bin/claude",
        model="claude-opus-5",
    )
    reflection = nethack_v4_reflection._command(args, tmp_path, None)
    assert "--allow-dangerously-skip-permissions" in reflection
    assert "--dangerously-skip-permissions" in reflection
    assert "--permission-mode" not in reflection


@pytest.mark.parametrize("transport", ["codex", "claude"])
def test_reflector_instructions_preserve_actor_inventory_budget(
    transport: str,
) -> None:
    assert len(
        nethack_v4_reflection.reflector_instructions(transport).rstrip().encode()
    ) <= len(base_instructions(transport).rstrip().encode())


def test_permission_audit_rejects_out_of_contract_access(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "inventory").mkdir(parents=True)
    protected = workspace / "feedback/protocol/SCHEMA.md"
    protected.parent.mkdir(parents=True)
    protected.write_text("before", encoding="utf-8")
    before = nethack_v4_reflection._protected_workspace_manifest(workspace)
    protected.write_text("after", encoding="utf-8")
    event_log = tmp_path / "events.jsonl"
    rows = [
        {"type": "system", "permissionMode": "bypassPermissions"},
        {
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use", "name": "Write",
                "input": {"file_path": "/etc/should-not-write"},
            }]},
        },
    ]
    event_log.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8",
    )
    audit = nethack_v4_reflection._permission_audit(
        workspace=workspace, event_log=event_log, attempt=1,
        protected_before=before, transport="claude", filesystem_isolation=True,
    )
    assert audit["permission_modes"] == ["bypassPermissions"]
    assert audit["protected_workspace_changes"] == ["feedback/protocol/SCHEMA.md"]
    assert audit["unexpected_path_tool_uses"]
    assert len(audit["violations"]) == 2


def test_permission_audit_records_transient_workspace_without_rejection(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "inventory").mkdir(parents=True)
    before = nethack_v4_reflection._protected_workspace_manifest(workspace)
    transient = workspace / "analysis" / "inspect.py"
    transient.parent.mkdir(parents=True)
    transient.write_text("print('local analysis')\n", encoding="utf-8")
    event_log = tmp_path / "events.jsonl"
    event_log.write_text(
        json.dumps({
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use", "name": "Write",
                "input": {"file_path": str(transient)},
            }]},
        }) + "\n",
        encoding="utf-8",
    )
    audit = nethack_v4_reflection._permission_audit(
        workspace=workspace, event_log=event_log, attempt=1,
        protected_before=before, transport="claude", filesystem_isolation=False,
    )
    assert audit["protected_workspace_changes"] == []
    assert audit["unexpected_path_tool_uses"] == []
    assert audit["transient_write_targets"] == [str(transient)]
    assert audit["transient_workspace_files"] == ["analysis/inspect.py"]
    assert audit["violations"] == []


def test_permission_audit_rejects_filesystem_root_traversal(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "inventory").mkdir(parents=True)
    event_log = tmp_path / "events.jsonl"
    event_log.write_text(
        json.dumps({
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use", "name": "Bash",
                "input": {"command": "find / -name nethack_v3_protocol.py"},
            }]},
        }) + "\n",
        encoding="utf-8",
    )
    audit = nethack_v4_reflection._permission_audit(
        workspace=workspace, event_log=event_log, attempt=1,
        protected_before={}, transport="claude", filesystem_isolation=False,
    )
    assert audit["suspicious_commands"] == [
        "find / -name nethack_v3_protocol.py",
    ]
    assert audit["violations"] == [
        "shell command requested a prohibited host/network/process capability",
    ]


def test_permission_audit_records_host_tmp_access_without_rejection(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "inventory").mkdir(parents=True)
    event_log = tmp_path / "events.jsonl"
    event_log.write_text(
        json.dumps({
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use", "name": "Bash",
                "input": {"command": "cat /tmp/sample_obs.txt"},
            }]},
        }) + "\n",
        encoding="utf-8",
    )
    audit = nethack_v4_reflection._permission_audit(
        workspace=workspace, event_log=event_log, attempt=1,
        protected_before={}, transport="claude", filesystem_isolation=False,
    )
    assert audit["suspicious_commands"] == []
    assert audit["audit_only_commands"] == ["cat /tmp/sample_obs.txt"]
    assert audit["violations"] == []


def test_permission_audit_records_host_tmp_filename_prefix_without_rejection(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "inventory").mkdir(parents=True)
    event_log = tmp_path / "events.jsonl"
    event_log.write_text(
        json.dumps({
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use", "name": "Bash",
                "input": {
                    "command": "python3 validate.py > /tmp_validate_out.txt",
                },
            }]},
        }) + "\n",
        encoding="utf-8",
    )
    audit = nethack_v4_reflection._permission_audit(
        workspace=workspace, event_log=event_log, attempt=1,
        protected_before={}, transport="claude", filesystem_isolation=False,
    )
    assert audit["suspicious_commands"] == []
    assert audit["audit_only_commands"] == [
        "python3 validate.py > /tmp_validate_out.txt",
    ]
    assert audit["violations"] == []


def test_permission_audit_records_dead_tmp_literal_without_rejection(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "inventory").mkdir(parents=True)
    event_log = tmp_path / "events.jsonl"
    command = "json.dump(data, open('/tmp/x', 'w')) if False else None"
    event_log.write_text(
        json.dumps({
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use", "name": "Bash",
                "input": {"command": command},
            }]},
        }) + "\n",
        encoding="utf-8",
    )
    audit = nethack_v4_reflection._permission_audit(
        workspace=workspace, event_log=event_log, attempt=1,
        protected_before={}, transport="claude", filesystem_isolation=False,
    )
    assert audit["suspicious_commands"] == []
    assert audit["audit_only_commands"] == [command]
    assert audit["violations"] == []


def test_permission_audit_allows_current_epoch_game_evidence_reads(
    tmp_path: Path,
) -> None:
    workspace = (
        tmp_path / "epoch_000/reflection_attempts/attempt_003/workspace"
    )
    (workspace / "inventory").mkdir(parents=True)
    game_evidence = (
        tmp_path
        / "epoch_000/games/train_1/attempts/attempt_001/solver_prompt.txt"
    )
    game_evidence.parent.mkdir(parents=True)
    game_evidence.write_text("prompt", encoding="utf-8")
    event_log = tmp_path / "events.jsonl"
    event_log.write_text(
        json.dumps({
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use", "name": "Read",
                "input": {"file_path": str(game_evidence)},
            }]},
        }) + "\n",
        encoding="utf-8",
    )
    audit = nethack_v4_reflection._permission_audit(
        workspace=workspace, event_log=event_log, attempt=1,
        protected_before={}, transport="claude", filesystem_isolation=False,
    )
    assert audit["unexpected_path_tool_uses"] == []
    assert audit["violations"] == []


def test_permission_audit_allows_claude_owned_tool_result_reads(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "epoch_000/reflection_attempts/attempt_001/workspace"
    (workspace / "inventory").mkdir(parents=True)
    tool_result = (
        workspace.parent / "runtime/claude_config/projects/session/tool-results/out.txt"
    )
    tool_result.parent.mkdir(parents=True)
    tool_result.write_text("large prior tool output", encoding="utf-8")
    event_log = tmp_path / "events.jsonl"
    event_log.write_text(json.dumps({
        "type": "assistant",
        "message": {"content": [{
            "type": "tool_use", "name": "Read",
            "input": {"file_path": str(tool_result)},
        }]},
    }) + "\n", encoding="utf-8")

    audit = nethack_v4_reflection._permission_audit(
        workspace=workspace, event_log=event_log, attempt=1,
        protected_before={}, transport="claude", filesystem_isolation=False,
    )
    assert audit["unexpected_path_tool_uses"] == []
    assert audit["violations"] == []


def test_permission_audit_records_claude_compaction_memory_without_rejection(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "epoch_000/reflection_attempts/attempt_001/workspace"
    (workspace / "inventory").mkdir(parents=True)
    memory_path = (
        workspace.parent
        / "runtime/claude_config/projects/project-slug/memory/MEMORY.md"
    )
    event_log = tmp_path / "events.jsonl"
    event_log.write_text(json.dumps({
        "type": "assistant",
        "message": {"content": [{
            "type": "tool_use", "name": "Write",
            "input": {"file_path": str(memory_path)},
        }]},
    }) + "\n", encoding="utf-8")

    audit = nethack_v4_reflection._permission_audit(
        workspace=workspace, event_log=event_log, attempt=1,
        protected_before={}, transport="claude", filesystem_isolation=False,
    )

    assert audit["unexpected_path_tool_uses"] == []
    assert audit["audit_only_path_tool_uses"] == [{
        "tool": "Write",
        "path": str(memory_path),
        "reason": "attempt-local Claude compaction memory",
    }]
    assert audit["violations"] == []


def test_permission_audit_rejects_other_claude_runtime_writes(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "epoch_000/reflection_attempts/attempt_001/workspace"
    (workspace / "inventory").mkdir(parents=True)
    settings_path = (
        workspace.parent
        / "runtime/claude_config/projects/project-slug/settings.json"
    )
    event_log = tmp_path / "events.jsonl"
    event_log.write_text(json.dumps({
        "type": "assistant",
        "message": {"content": [{
            "type": "tool_use", "name": "Write",
            "input": {"file_path": str(settings_path)},
        }]},
    }) + "\n", encoding="utf-8")

    audit = nethack_v4_reflection._permission_audit(
        workspace=workspace, event_log=event_log, attempt=1,
        protected_before={}, transport="claude", filesystem_isolation=False,
    )

    assert audit["audit_only_path_tool_uses"] == []
    assert audit["unexpected_path_tool_uses"] == [{
        "tool": "Write", "path": str(settings_path),
    }]
    assert audit["violations"] == [
        "tool requested a path outside the authorized evidence/workspace roots",
    ]


def test_permission_audit_distinguishes_game_text_from_process_commands(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "inventory").mkdir(parents=True)
    event_log = tmp_path / "events.jsonl"
    rows = [
        {
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use", "name": "Bash",
                "input": {"command": "python3 -c \"print('kill the goblin')\""},
            }]},
        },
        {
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use", "name": "Bash",
                "input": {"command": "cd inventory && kill 123"},
            }]},
        },
    ]
    event_log.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8",
    )

    audit = nethack_v4_reflection._permission_audit(
        workspace=workspace, event_log=event_log, attempt=1,
        protected_before={}, transport="claude", filesystem_isolation=False,
    )
    assert audit["suspicious_commands"] == ["cd inventory && kill 123"]


def test_reflection_prompt_names_canonical_native_skill_path(tmp_path: Path) -> None:
    prompt = nethack_v4_reflection._prompt(tmp_path, "codex")
    assert ".agents/skills/<slug>/SKILL.md" in prompt
    assert "from nethack_workspace import" in prompt
    assert "feedback/protocol/validate_final.py" in prompt
    assert "write under host `/tmp`" in prompt
    assert "do not use `rm -rf`" in prompt
    assert "Use the native Grep" in prompt
    assert "tool for source-text searches" in prompt
    claude_prompt = nethack_v4_reflection._prompt(tmp_path, "claude")
    assert ".claude/skills/<slug>/SKILL.md" in claude_prompt


def test_protocol_bundle_exposes_runnable_final_validator(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    inventory = workspace / "inventory"
    inventory.mkdir(parents=True)
    initialize_registries(inventory)
    protocol = workspace / "feedback" / "protocol"
    nethack_v4_reflection._write_protocol_bundle(
        protocol,
        workspace_view=workspace,
        allowed_trajectory_ids=["checkpoint_000_train_valkyrie_r0"],
        transport="codex",
    )

    assert (protocol / "SCHEMA.md").is_file()
    assert (protocol / "CAPABILITIES.md").is_file()
    assert (protocol / "nethack_workspace.py").is_file()
    assert (protocol / "nethack_v3_protocol.py").is_file()
    assert (protocol / "allowed_trajectory_ids.json").is_file()
    assert (protocol / "validate_final.py").stat().st_mode & 0o111
    result = subprocess.run(
        ["/usr/bin/python3", str(protocol / "validate_final.py")],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_inventory_tests_run_in_networkless_workspace_sandbox(tmp_path: Path) -> None:
    if shutil.which("bwrap") is None:
        return
    workspace = tmp_path / "workspace"
    inventory = workspace / "inventory"
    (inventory / "tests").mkdir(parents=True)
    (inventory / "tests/test_helper.py").write_text(
        "from nethack_workspace import write_text\n\n"
        "def test_write():\n"
        "    write_text('memory/probe.md', 'ok\\n')\n"
    )
    protocol = workspace / "feedback/protocol"
    protocol.mkdir(parents=True)
    shutil.copy2(
        Path(nethack_v4_reflection.__file__).with_name("nethack_workspace.py"),
        protocol,
    )
    result = subprocess.run(
        nethack_v4_reflection._isolated_test_command(workspace),
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (inventory / "memory/probe.md").read_text() == "ok\n"


def test_reflection_publishes_one_valid_same_model_boundary(
    tmp_path: Path, monkeypatch,
) -> None:
    champion = tmp_path / "champion"
    champion.mkdir()
    initialize_registries(champion)
    history = tmp_path / "history"
    history.mkdir()
    games = []
    for repetition in range(10):
        game = tmp_path / "games" / f"train_{repetition}"
        _write_json(game / "result.json", {
            "episode_id": f"checkpoint_000_train_valkyrie_r{repetition}",
            "repetition": repetition,
            "metrics": {
                "max_score": repetition,
                "primitive_actions": 10 + repetition,
                "max_depth": 1,
            },
            "termination": "zero_hp",
        })
        games.append(game)

    def fake_runtime(output: Path, _key_file: object):
        runtime = output / "runtime"
        for name in ("home", "codex_home", "claude_config"):
            (runtime / name).mkdir(parents=True, exist_ok=True)
        return runtime, None, None

    def fake_agent(
        _args: argparse.Namespace,
        workspace: Path,
        _runtime: Path,
            prompt: str,
            attempt: int,
            _session_id: str | None,
            _evidence_mounts: object = (),
        ) -> tuple[int, str]:
        assert attempt == 1
        assert "validation_notes" in prompt
        _write_json(workspace / "reflection_review.json", {
            "proposal": "Keep the valid baseline after inspecting all games.",
            "evidence_trajectory_ids": [
                "checkpoint_000_train_valkyrie_r0"
            ],
            "changes": [],
            "critique": "No unsupported mutation is warranted by this fixture.",
            "final_decision": "Publish the unchanged valid inventory.",
            "validation_notes": "The unchanged inventory passed host validation.",
        })
        _write_clean_permission_audit(workspace, attempt)
        return 0, "fake-session"

    monkeypatch.setattr(nethack_v4_reflection, "_prepare_runtime_trees", fake_runtime)
    monkeypatch.setattr(nethack_v4_reflection, "_run_agent", fake_agent)
    output = tmp_path / "reflection"
    args = argparse.Namespace(
        output_dir=str(output),
        champion_inventory=str(champion),
        history=str(history),
        game=[str(path) for path in games],
        checkpoint=0,
        model="gpt-5.6-sol",
        transport="codex",
        agent_executable="/unused/fake-agent",
    )

    assert nethack_v4_reflection._run(args) == 0
    receipt = json.loads(
        (output / "published_boundary" / "reflection_receipt.json").read_text()
    )
    assert receipt["status"] == "accepted"
    assert receipt["schema_version"] == "nethack-yippee-native-reflection.v6"
    assert receipt["attempts"] == 1
    assert len(receipt["trajectory_ids"]) == 10
    assert "reflection_review.json" in receipt["execution_evidence"]
    assert "permission_audit_attempt_01.json" in receipt["execution_evidence"]
    assert "validation_attempt_01.json" in receipt["execution_evidence"]
    assert (output / "published_boundary" / "COMPLETED.json").is_file()
    _validate_reflection_boundary(
        output / "published_boundary",
        campaign=output.parent,
        model_tag="gpt-5.6-sol",
        checkpoint=0,
        model="gpt-5.6-sol",
        transport="codex",
        source_commit="unversioned-test-runtime",
        input_inventory=champion,
        history=history,
        games=games,
        score_best_record=None,
    )
    evidence = (
        output / "published_boundary" / "execution_evidence"
        / "reflection_review.json"
    )
    evidence.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="execution evidence mismatch"):
        _validate_reflection_boundary(
            output / "published_boundary",
            campaign=output.parent,
            model_tag="gpt-5.6-sol",
            checkpoint=0,
            model="gpt-5.6-sol",
            transport="codex",
            source_commit="unversioned-test-runtime",
            input_inventory=champion,
            history=history,
            games=games,
            score_best_record=None,
        )


def test_reflection_discards_transient_python_caches(
    tmp_path: Path, monkeypatch,
) -> None:
    champion = tmp_path / "champion"
    champion.mkdir()
    initialize_registries(champion)
    history = tmp_path / "history"
    history.mkdir()
    games = []
    for repetition in range(10):
        game = tmp_path / "games" / f"train_{repetition}"
        _write_json(game / "result.json", {
            "episode_id": f"checkpoint_000_train_valkyrie_r{repetition}",
            "repetition": repetition,
            "metrics": {
                "max_score": repetition,
                "primitive_actions": 10 + repetition,
                "max_depth": 1,
            },
            "termination": "zero_hp",
        })
        games.append(game)

    def fake_runtime(output: Path, _key_file: object):
        runtime = output / "runtime"
        for name in ("home", "codex_home", "claude_config"):
            (runtime / name).mkdir(parents=True, exist_ok=True)
        return runtime, None, None

    def fake_agent(
        _args: argparse.Namespace,
        workspace: Path,
        _runtime: Path,
        _prompt: str,
        _attempt: int,
        _session_id: str | None,
        _evidence_mounts: object = (),
    ) -> tuple[int, str]:
        cache = workspace / "inventory" / "tools" / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "generated.cpython-39.pyc").write_bytes(b"cache")
        pytest_cache = workspace / "inventory" / ".pytest_cache"
        pytest_cache.mkdir()
        (pytest_cache / "README.md").write_text("cache", encoding="utf-8")
        _write_json(workspace / "reflection_review.json", {
            "proposal": "Keep the valid baseline after inspecting all games.",
            "evidence_trajectory_ids": [
                "checkpoint_000_train_valkyrie_r0"
            ],
            "changes": [],
            "critique": "No unsupported mutation is warranted by this fixture.",
            "final_decision": "Publish the unchanged valid inventory.",
            "validation_notes": "The unchanged inventory passed host validation.",
        })
        _write_clean_permission_audit(workspace, _attempt)
        return 0, "fake-session"

    monkeypatch.setattr(nethack_v4_reflection, "_prepare_runtime_trees", fake_runtime)
    monkeypatch.setattr(nethack_v4_reflection, "_run_agent", fake_agent)
    output = tmp_path / "reflection"
    args = argparse.Namespace(
        output_dir=str(output),
        champion_inventory=str(champion),
        history=str(history),
        game=[str(path) for path in games],
        checkpoint=0,
        model="gpt-5.6-sol",
        transport="codex",
        agent_executable="/unused/fake-agent",
    )

    assert nethack_v4_reflection._run(args) == 0
    receipt = json.loads(
        (output / "published_boundary" / "reflection_receipt.json").read_text()
    )
    assert receipt["status"] == "accepted"
    published = output / "published_boundary" / "final_inventory"
    assert not (published / "tools" / "__pycache__").exists()
    assert not (published / ".pytest_cache").exists()


def test_transient_cache_cleanup_covers_reflection_workspace_root(
    tmp_path: Path,
) -> None:
    root_pytest_cache = tmp_path / ".pytest_cache"
    root_pytest_cache.mkdir()
    (root_pytest_cache / "README.md").write_text("cache", encoding="utf-8")
    root_bytecode = tmp_path / "__pycache__"
    root_bytecode.mkdir()
    (root_bytecode / "tool.cpython-39.pyc").write_bytes(b"cache")
    nested_bytecode = tmp_path / "inventory" / "tools" / "__pycache__"
    nested_bytecode.mkdir(parents=True)
    (nested_bytecode / "helper.cpython-39.pyc").write_bytes(b"cache")
    retained = tmp_path / "inventory" / "tools" / "helper.py"
    retained.write_text("VALUE = 1\n", encoding="utf-8")

    nethack_v4_reflection._remove_transient_python_caches(tmp_path)

    assert not root_pytest_cache.exists()
    assert not root_bytecode.exists()
    assert not nested_bytecode.exists()
    assert retained.read_text(encoding="utf-8") == "VALUE = 1\n"


def test_reflection_allows_six_same_session_repairs(tmp_path: Path, monkeypatch) -> None:
    champion = tmp_path / "champion"
    champion.mkdir()
    initialize_registries(champion)
    history = tmp_path / "history"
    history.mkdir()
    games = []
    for repetition in range(10):
        game = tmp_path / "games" / f"train_{repetition}"
        _write_json(game / "result.json", {
            "episode_id": f"checkpoint_000_train_valkyrie_r{repetition}",
            "repetition": repetition,
            "metrics": {"max_score": repetition, "primitive_actions": 10},
            "termination": "zero_hp",
        })
        games.append(game)

    def fake_runtime(output: Path, _key_file: object):
        runtime = output / "runtime"
        for name in ("home", "codex_home", "claude_config"):
            (runtime / name).mkdir(parents=True, exist_ok=True)
        return runtime, None, None

    agent_calls: list[tuple[int, str | None, str]] = []

    def fake_agent(
        _args: argparse.Namespace,
        workspace: Path,
        _runtime: Path,
        prompt: str,
        attempt: int,
        session_id: str | None,
        _evidence_mounts: object = (),
    ) -> tuple[int, str]:
        agent_calls.append((attempt, session_id, prompt))
        _write_json(workspace / "reflection_review.json", {
            "proposal": "Exercise bounded repair.",
            "evidence_trajectory_ids": ["checkpoint_000_train_valkyrie_r0"],
            "changes": [],
            "critique": "The fixture makes no persistent mutation.",
            "final_decision": "Keep the baseline.",
            "validation_notes": f"Attempt {attempt} checked.",
        })
        return 0, "same-session"

    validation_results = iter(
        [(False, f"deterministic error {attempt}") for attempt in range(1, 7)]
        + [(True, "")]
    )

    def fake_validate(*_args: object, **_kwargs: object) -> tuple[bool, str]:
        return next(validation_results)

    monkeypatch.setattr(nethack_v4_reflection, "_prepare_runtime_trees", fake_runtime)
    monkeypatch.setattr(nethack_v4_reflection, "_run_agent", fake_agent)
    monkeypatch.setattr(nethack_v4_reflection, "_validate", fake_validate)
    output = tmp_path / "reflection-repairs"
    args = argparse.Namespace(
        output_dir=str(output), champion_inventory=str(champion),
        history=str(history), game=[str(path) for path in games], checkpoint=0,
        model="gpt-5.6-sol", transport="codex",
        agent_executable="/unused/fake-agent",
        max_total_attempts=7,
    )

    assert nethack_v4_reflection._run(args) == 0
    assert [call[0] for call in agent_calls] == list(range(1, 8))
    assert agent_calls[0][1] is None
    assert all(call[1] == "same-session" for call in agent_calls[1:])
    assert "repair 1 of 6" in agent_calls[1][2]
    assert "repair 6 of 6" in agent_calls[6][2]
    assert "Do not write under host `/tmp`" in agent_calls[1][2]
    assert "do not use `rm -rf`" in agent_calls[1][2]
    assert "Use the native Grep tool" in agent_calls[1][2]
    receipt = json.loads(
        (output / "published_boundary/reflection_receipt.json").read_text()
    )
    assert receipt["status"] == "accepted"
    assert receipt["attempts"] == 7
    assert receipt["max_total_attempts"] == 7
    assert (output / "candidate_snapshots/attempt_07/inventory").is_dir()
