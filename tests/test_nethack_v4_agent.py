from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from nethack_llm import nethack_v4_agent as agent_module
from nethack_llm.nethack import ROLE_CHARACTERS
from nethack_llm.nethack_v4_agent import (
    BASE_INSTRUCTIONS,
    SOLVER_PROMPT,
    base_instructions,
    _explicit_rate_limit as agent_terminal_rate_limit,
    _extract_yippee_game_doc,
    _game_server,
    _init,
    _interface_doc,
    _isolated_agent_command,
    ISOLATED_WORKSPACE,
    _run,
    _service_cgroup_procs_path,
    _stable_tree_manifest,
    _terminate_service_children,
    _wait_for_rate_limit,
    _write_nh_script,
)
from nethack_llm.nethack_v3_protocol import initialize_registries
from nethack_llm.nethack_v4_attempts import reserve_attempt
from nethack_llm.nethack_v4_verifier import (
    _expected_seed_and_replacement,
    _repeated_clean_exit_evidence_errors,
    _reconcile_post_result_workspace_write,
    is_checkpoint_eligible_termination,
    scheduled_seed,
    verify_game_attempt,
)
from nethack_llm.nethack_v4_verifier import (
    _explicit_terminal_rate_limit as verifier_terminal_rate_limit,
)


def test_v4_prompt_hides_host_budgets_and_checkpoint() -> None:
    combined = SOLVER_PROMPT + BASE_INSTRUCTIONS
    for forbidden in ("checkpoint", "10,000", "20,000", "remaining time"):
        assert forbidden not in combined
    assert "./nh.sh reset" in SOLVER_PROMPT
    assert "memory/main.md" in combined
    assert "only this game workspace" in SOLVER_PROMPT
    assert "do not inspect parent directories" in combined.lower()
    assert "CAPABILITIES.md" in combined
    assert "from nethack_workspace import" in combined
    assert ".agents/skills" in base_instructions("codex")
    assert ".claude/skills" in base_instructions("claude")


def test_game_server_keeps_all_nle_requests_on_one_thread() -> None:
    server = _game_server(SimpleNamespace())
    try:
        assert type(server) is HTTPServer
    finally:
        server.server_close()


def test_workspace_manifest_waits_for_late_scratch_write(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    state = scratch / "solver_state.json"
    state.write_text('{"phase":"old"}\n')

    def finish_write() -> None:
        time.sleep(0.05)
        state.write_text('{"phase":"final"}\n')

    writer = threading.Thread(target=finish_write)
    writer.start()
    manifest, quiesced = _stable_tree_manifest(
        tmp_path, stable_seconds=0.1, timeout_seconds=1.0, poll_seconds=0.01,
    )
    writer.join(timeout=1)
    assert manifest["scratch/solver_state.json"] == hashlib.sha256(
        state.read_bytes()
    ).hexdigest()
    assert quiesced is True


def test_service_child_cleanup_is_disabled_outside_dedicated_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_agent._service_cgroup_procs_path", lambda: None,
    )
    assert _terminate_service_children() == {
        "service_managed": False, "available": False, "terminated": [],
        "killed": [], "remaining": None,
    }


def test_service_child_cleanup_fails_closed_when_cgroup_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_agent._service_cgroup_procs_path",
        lambda: tmp_path / "missing.service" / "cgroup.procs",
    )
    assert _terminate_service_children() == {
        "service_managed": True, "available": False, "terminated": [],
        "killed": [], "remaining": None,
    }


def test_service_child_cleanup_terminates_nested_cgroup_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "unit.service"
    nested = root / "nested"
    nested.mkdir(parents=True)
    own_pid = 100
    root_procs = root / "cgroup.procs"
    nested_procs = nested / "cgroup.procs"
    root_procs.write_text(f"{own_pid}\n101\n")
    nested_procs.write_text("102\n")
    signals: list[tuple[int, int]] = []

    def kill(pid: int, sig: int) -> None:
        signals.append((pid, sig))
        for path in (root_procs, nested_procs):
            values = [value for value in path.read_text().split() if int(value) != pid]
            path.write_text("\n".join(values) + ("\n" if values else ""))

    monkeypatch.setattr(
        "nethack_llm.nethack_v4_agent._service_cgroup_procs_path", lambda: root_procs,
    )
    monkeypatch.setattr("nethack_llm.nethack_v4_agent.os.getpid", lambda: own_pid)
    monkeypatch.setattr("nethack_llm.nethack_v4_agent.os.kill", kill)
    cleanup = _terminate_service_children(grace_seconds=0.1, poll_seconds=0.01)
    assert cleanup == {
        "service_managed": True, "available": True,
        "terminated": [101, 102], "killed": [], "remaining": [],
    }
    assert signals == [(101, signal.SIGTERM), (102, signal.SIGTERM)]


def test_service_child_cleanup_reports_survivors_after_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "unit.service"
    root.mkdir()
    procs = root / "cgroup.procs"
    procs.write_text("100\n101\n")
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_agent._service_cgroup_procs_path", lambda: procs,
    )
    monkeypatch.setattr("nethack_llm.nethack_v4_agent.os.getpid", lambda: 100)
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_agent.os.kill",
        lambda pid, sig: signals.append((pid, sig)),
    )
    cleanup = _terminate_service_children(grace_seconds=0, poll_seconds=0)
    assert cleanup["remaining"] == [101]
    assert signals == [(101, signal.SIGTERM), (101, signal.SIGKILL)]


def test_service_child_cleanup_fails_closed_on_final_read_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "unit.service"
    root.mkdir()
    procs = root / "cgroup.procs"
    procs.write_text("100\n101\n")

    def kill(pid: int, sig: int) -> None:
        if sig == signal.SIGKILL:
            procs.unlink()

    monkeypatch.setattr(
        "nethack_llm.nethack_v4_agent._service_cgroup_procs_path", lambda: procs,
    )
    monkeypatch.setattr("nethack_llm.nethack_v4_agent.os.getpid", lambda: 100)
    monkeypatch.setattr("nethack_llm.nethack_v4_agent.os.kill", kill)
    cleanup = _terminate_service_children(grace_seconds=0, poll_seconds=0)
    assert cleanup == {
        "service_managed": True, "available": False, "terminated": [101],
        "killed": [101], "remaining": None,
    }


def test_verifier_reconciles_only_bounded_post_result_scratch_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempt = (
        tmp_path / "model" / "epochs" / "epoch_004" / "games" / "train_4"
        / "attempts" / "attempt_001"
    )
    workspace = attempt / "workspace" / "scratch"
    workspace.mkdir(parents=True)
    state = workspace / "solver_state.json"
    state.write_text('{"phase":"sealed"}\n')
    recorded = hashlib.sha256(state.read_bytes()).hexdigest()
    result_path = attempt / "result.json"
    result_path.write_text("{}\n")
    time.sleep(0.01)
    state.write_text('{"phase":"late-final"}\n')
    actual = hashlib.sha256(state.read_bytes()).hexdigest()
    result = {
        "termination": "died",
        "final_workspace_manifest": {"scratch/solver_state.json": recorded},
    }
    actual_manifest = {"scratch/solver_state.json": actual}
    assert _reconcile_post_result_workspace_write(
        attempt_root=attempt, result=result, actual_manifest=actual_manifest,
    ) is None

    evidence = {
        "schema_version": "nethack-yippee-post-result-scratch-reconciliation.v1",
        "attempt": str(attempt),
        "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
        "termination": "died",
        "recorded_manifest_sha256": hashlib.sha256(json.dumps(
            result["final_workspace_manifest"], ensure_ascii=True,
            separators=(",", ":"), sort_keys=True,
        ).encode()).hexdigest(),
        "actual_manifest_sha256": hashlib.sha256(json.dumps(
            actual_manifest, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
        ).encode()).hexdigest(),
        "changes": [{
            "path": "scratch/solver_state.json",
            "recorded_sha256": recorded,
            "actual_sha256": actual,
            "mtime_ns": state.stat().st_mtime_ns,
            "result_mtime_ns": result_path.stat().st_mtime_ns,
            "post_result_delta_ns": state.stat().st_mtime_ns - result_path.stat().st_mtime_ns,
        }],
        "authorized_at": "test",
        "reason": "test host authorization",
    }
    authorization_root = tmp_path / "host-authorizations"
    authorization_root.mkdir()
    authorization = authorization_root / f"{evidence['result_sha256']}.json"
    authorization.write_text(json.dumps(evidence))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_verifier.HOST_RECONCILIATION_ROOT", authorization_root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_verifier._trusted_host_authorization",
        lambda path: path == authorization,
    )
    reconciliation = _reconcile_post_result_workspace_write(
        attempt_root=attempt, result=result, actual_manifest=actual_manifest,
    )
    assert reconciliation is not None
    assert reconciliation["authorization_sha256"]

    late_ns = result_path.stat().st_mtime_ns + 5_100_000_000
    os.utime(state, ns=(late_ns, late_ns))
    evidence["changes"][0]["mtime_ns"] = late_ns
    evidence["changes"][0]["post_result_delta_ns"] = 5_100_000_000
    authorization.write_text(json.dumps(evidence))
    assert _reconcile_post_result_workspace_write(
        attempt_root=attempt, result=result, actual_manifest=actual_manifest,
    ) is None

    os.utime(
        state,
        ns=(
            result_path.stat().st_mtime_ns + 10_000_000,
            result_path.stat().st_mtime_ns + 10_000_000,
        ),
    )
    evidence["changes"][0]["mtime_ns"] = state.stat().st_mtime_ns
    evidence["changes"][0]["post_result_delta_ns"] = (
        state.stat().st_mtime_ns - result_path.stat().st_mtime_ns
    )
    authorization.write_text(json.dumps(evidence))

    result["termination"] = "game_wall_time_limit"
    evidence["termination"] = "game_wall_time_limit"
    authorization.write_text(json.dumps(evidence))
    assert _reconcile_post_result_workspace_write(
        attempt_root=attempt, result=result, actual_manifest=actual_manifest,
    ) is not None
    result["termination"] = "died"
    evidence["termination"] = "died"
    authorization.write_text(json.dumps(evidence))

    assert _reconcile_post_result_workspace_write(
        attempt_root=attempt, result=result,
        actual_manifest={"scratch/solver_state.json": actual, "AGENTS.md": "f" * 64},
    ) is None
    state.write_text('{"phase":"later-tamper"}\n')
    assert _reconcile_post_result_workspace_write(
        attempt_root=attempt, result=result,
        actual_manifest={
            "scratch/solver_state.json": hashlib.sha256(state.read_bytes()).hexdigest(),
        },
    ) is None


def test_verifier_allows_only_known_episode_state_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempt = (
        tmp_path / "model" / "epochs" / "epoch_001" / "games" / "train_5"
        / "attempts" / "attempt_001"
    )
    workspace = attempt / "workspace"
    workspace.mkdir(parents=True)
    paths = (
        "memory/levels.json",
        "memory/prayer_log.json",
        "scratch/nhctl_last.txt",
        "scratch/nhctl_state.json",
        "scratch/o.txt",
    )
    recorded: dict[str, str] = {}
    for relative in paths:
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("before\n")
        recorded[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    result_path = attempt / "result.json"
    result_path.write_text("{}\n")
    time.sleep(0.01)
    for relative in paths:
        (workspace / relative).write_text("after\n")
    actual = {
        relative: hashlib.sha256((workspace / relative).read_bytes()).hexdigest()
        for relative in paths
    }
    result = {"termination": "died", "final_workspace_manifest": recorded}
    evidence = {
        "schema_version": "nethack-yippee-post-result-scratch-reconciliation.v1",
        "attempt": str(attempt),
        "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
        "termination": "died",
        "recorded_manifest_sha256": hashlib.sha256(json.dumps(
            recorded, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
        ).encode()).hexdigest(),
        "actual_manifest_sha256": hashlib.sha256(json.dumps(
            actual, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
        ).encode()).hexdigest(),
        "changes": [
            {
                "path": relative,
                "recorded_sha256": recorded[relative],
                "actual_sha256": actual[relative],
                "mtime_ns": (workspace / relative).stat().st_mtime_ns,
                "result_mtime_ns": result_path.stat().st_mtime_ns,
                "post_result_delta_ns": (
                    (workspace / relative).stat().st_mtime_ns
                    - result_path.stat().st_mtime_ns
                ),
            }
            for relative in sorted(paths)
        ],
        "authorized_at": "test",
        "reason": "test host authorization",
    }
    authorization_root = tmp_path / "host-authorizations"
    authorization_root.mkdir()
    authorization = authorization_root / f"{evidence['result_sha256']}.json"
    authorization.write_text(json.dumps(evidence))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_verifier.HOST_RECONCILIATION_ROOT",
        authorization_root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_verifier._trusted_host_authorization",
        lambda path: path == authorization,
    )
    assert _reconcile_post_result_workspace_write(
        attempt_root=attempt, result=result, actual_manifest=actual,
    ) is not None
    assert _reconcile_post_result_workspace_write(
        attempt_root=attempt, result=result,
        actual_manifest={**actual, "memory/main.md": "f" * 64},
    ) is None
    assert _reconcile_post_result_workspace_write(
        attempt_root=attempt, result=result,
        actual_manifest={**actual, "scratch/other.txt": "f" * 64},
    ) is None


def test_rate_limit_wait_does_not_consume_gameplay_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]

    class Controller:
        finished = False
        reason: str | None = None

        def truncate(self, reason: str) -> None:
            self.reason = reason
            self.finished = True

    monkeypatch.setattr(
        "nethack_llm.nethack_v4_agent.time.monotonic", lambda: now[0],
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_agent.time.sleep",
        lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    controller = Controller()
    can_continue, waited = _wait_for_rate_limit(
        controller, seconds=10, prior_infrastructure_wait_seconds=0,
        game_wall_seconds=3,
    )
    assert can_continue
    assert controller.reason is None
    assert waited == 10


def test_replacement_seed_is_scoped_to_one_logical_slot() -> None:
    config = {
        "games_per_checkpoint": 10,
        "seed_schedule": {"base_seed": 0},
        "replacement_seeds": {
            "opus5/0/2": {
                "seed": 1_000_000_002,
                "supersedes_attempt": "attempt_001",
            },
        },
    }
    seed, replacement = _expected_seed_and_replacement(config, "opus5", 0, 2)
    assert seed == 1_000_000_002
    assert replacement == config["replacement_seeds"]["opus5/0/2"]
    assert _expected_seed_and_replacement(config, "opus5", 0, 3) == (3, None)
    assert _expected_seed_and_replacement(config, "sol", 0, 2) == (2, None)


def test_fixed_seed_schedule_repeats_one_world_across_slots_and_checkpoints() -> None:
    config = {
        "games_per_checkpoint": 10,
        "seed_schedule": {"mode": "fixed", "fixed_seed": 400},
        "replacement_seeds": {},
    }
    assert {
        scheduled_seed(config, checkpoint, repetition)
        for checkpoint in (41, 72, 100)
        for repetition in range(10)
    } == {400}
    assert _expected_seed_and_replacement(config, "opus55", 73, 8) == (400, None)


@pytest.mark.parametrize(
    "schedule",
    [
        {"mode": "fixed"},
        {"mode": "fixed", "fixed_seed": -1},
        {"mode": "fixed", "fixed_seed": True},
        {"mode": "unknown", "fixed_seed": 400},
    ],
)
def test_invalid_seed_schedule_is_rejected(schedule: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        scheduled_seed({"seed_schedule": schedule}, 41, 0)


def test_same_seed_replacement_policy_rejects_new_different_seed() -> None:
    config = {
        "games_per_checkpoint": 10,
        "seed_schedule": {"base_seed": 0},
        "replacement_seed_policy": {
            "mode": "same_seed",
            "grandfathered_different_seed_slots": [],
        },
        "replacement_seeds": {
            "opus5/3/2": {"seed": 1_000_000_032},
        },
    }
    with pytest.raises(ValueError, match="must equal the scheduled seed"):
        _expected_seed_and_replacement(config, "opus5", 3, 2)


def test_same_seed_replacement_policy_accepts_original_and_grandfathered_seeds() -> None:
    config = {
        "games_per_checkpoint": 10,
        "seed_schedule": {"base_seed": 0},
        "replacement_seed_policy": {
            "mode": "same_seed",
            "grandfathered_different_seed_slots": ["opus48/3/2"],
        },
        "replacement_seeds": {
            "opus5/3/2": {"seed": 32},
            "opus48/3/2": {"seed": 1_000_000_032},
        },
    }
    assert _expected_seed_and_replacement(config, "opus5", 3, 2)[0] == 32
    assert _expected_seed_and_replacement(config, "opus48", 3, 2)[0] == 1_000_000_032


def test_verifier_does_not_reuse_historical_rate_limit_for_later_error() -> None:
    assert not verifier_terminal_rate_limit([
        {"type": "system", "subtype": "api_retry", "error_status": 429},
        {"type": "result", "terminal_reason": "api_error", "api_error_status": 500},
    ])
    assert verifier_terminal_rate_limit([
        {"type": "result", "terminal_reason": "api_error", "api_error_status": 429},
    ])


def test_codex_turn_failed_rate_limit_is_terminal_and_retryable(tmp_path: Path) -> None:
    events = [
        {"type": "error", "message": "Reconnecting... rate limit exceeded"},
        {
            "type": "turn.failed",
            "error": {"message": "rate limit exceeded for route: 900/900 in 600s"},
        },
    ]
    path = tmp_path / "agent_events.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in events))
    assert agent_terminal_rate_limit(path, 0)
    assert verifier_terminal_rate_limit(events)


def test_codex_historical_rate_limit_does_not_mask_later_failure(tmp_path: Path) -> None:
    events = [
        {
            "type": "turn.failed",
            "error": {"message": "rate limit exceeded for route: 900/900 in 600s"},
        },
        {"type": "turn.failed", "error": {"message": "unrelated failure"}},
    ]
    path = tmp_path / "agent_events.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in events))
    assert not agent_terminal_rate_limit(path, 0)
    assert not verifier_terminal_rate_limit(events)


def test_filesystem_isolation_hides_home_and_preserves_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    runtime = tmp_path / "runtime"
    workspace.mkdir()
    for name in ("home", "codex_home", "claude_config"):
        (runtime / name).mkdir(parents=True, exist_ok=True)
    command = _isolated_agent_command(
        [
            "/bin/sh", "-c",
            "test ! -e /home/harman/.codex && "
            "printf isolated > /home/harman/workspace/proof",
        ],
        workspace=workspace,
        runtime=runtime,
    )
    subprocess.run(command, check=True)
    assert (workspace / "proof").read_text() == "isolated"


def test_filesystem_isolation_can_import_workspace_api(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    runtime = tmp_path / "runtime"
    workspace.mkdir()
    for name in ("home", "codex_home", "claude_config"):
        (runtime / name).mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        Path(agent_module.__file__).with_name("nethack_workspace.py"),
        workspace / "nethack_workspace.py",
    )
    command = _isolated_agent_command(
        [
            "/usr/bin/python3", "-c",
            "import nethack_workspace; print(nethack_workspace.MAX_TEXT_BYTES)",
        ],
        workspace=workspace,
        runtime=runtime,
    )
    environment = {
        **os.environ,
        "PYTHONPATH": str(ISOLATED_WORKSPACE),
        "NETHACK_WORKSPACE_ROOT": str(ISOLATED_WORKSPACE),
    }
    result = subprocess.run(
        command, env=environment, text=True, capture_output=True, check=True,
    )
    assert result.stdout.strip() == str(1024 * 1024)


def test_filesystem_isolation_does_not_recursively_bind_host_root(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    runtime = tmp_path / "runtime"
    workspace.mkdir()
    for name in ("home", "codex_home", "claude_config"):
        (runtime / name).mkdir(parents=True, exist_ok=True)

    command = _isolated_agent_command(
        ["/bin/true"], workspace=workspace, runtime=runtime,
    )

    triples = list(zip(command, command[1:], command[2:]))
    assert ("--ro-bind", "/", "/") not in triples
    assert ("--tmpfs", "/") in list(zip(command, command[1:]))


def test_v4_character_is_lawful_dwarf_valkyrie() -> None:
    assert ROLE_CHARACTERS["valkyrie_dwarf_lawful"][0] == "Val-dwa-law-fem"


def test_interface_has_only_yippee_commands() -> None:
    text = _interface_doc([{"action": "north", "description": "move north"}])
    assert "./nh.sh reset" in text
    assert "./nh.sh stats" in text
    assert "./nh.sh <action>" in text
    assert "run_skill" not in text
    assert "MCP" not in text


def test_generated_nh_script_is_valid_bash(tmp_path: Path) -> None:
    class Reply(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            encoded = json.dumps({
                "observation": "map", "game_over": False,
                "stats": {"score": 12, "hp": 16, "max_hp": 18,
                          "dungeon_level": 2, "exp_level": 3, "steps": 4},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Reply)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _write_nh_script(tmp_path, int(server.server_address[1]), "a" * 64)
    subprocess.run(["bash", "-n", str(tmp_path / "nh.sh")], check=True)
    result = subprocess.run(
        [str(tmp_path / "nh.sh"), "reset"], text=True, capture_output=True,
        timeout=30, check=True,
    )
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    assert "Score:12 HP:16/18 Dlvl:2 XL:3 Steps:4" in result.stdout
    text = (tmp_path / "nh.sh").read_text()
    assert "/reset" in text and "/stats" in text and "/step" in text
    assert "Authorization: Bearer" in text
    assert stat.S_IMODE((tmp_path / "nh.sh").stat().st_mode) == 0o500


def test_repeated_clean_exit_is_a_scored_agent_terminal() -> None:
    assert is_checkpoint_eligible_termination(
        "native_agent_repeated_clean_exit",
        primitive_actions=524,
        game_wall_seconds=7200,
    )
    assert is_checkpoint_eligible_termination(
        "native_agent_repeated_clean_exit",
        primitive_actions=0,
        game_wall_seconds=7200,
    )
    assert is_checkpoint_eligible_termination(
        "actor_forfeit", primitive_actions=146, game_wall_seconds=0,
    )


def test_legacy_repeated_clean_exit_requires_eight_proven_no_progress_returns() -> None:
    result = {
        "agent_invocations": 9,
        "return_code": 0,
        "transport": "codex",
    }
    invocations = [
        {"invocation": index, "epoch_seconds": float(index * 10)}
        for index in range(1, 10)
    ]
    trace = [
        {"type": "primitive_action", "epoch_seconds": 15.0},
        {
            "type": "episode_truncated",
            "reason": "native_agent_repeated_clean_exit",
        },
    ]
    events = [{"type": "turn.completed"} for _ in range(9)]
    assert _repeated_clean_exit_evidence_errors(
        result=result, trace=trace, events=events, invocations=invocations,
    ) == []

    trace[0]["epoch_seconds"] = 25.0
    assert "clean exit tail contains NetHack progress" in (
        _repeated_clean_exit_evidence_errors(
            result=result, trace=trace, events=events, invocations=invocations,
        )
    )
    assert "clean exit lacks exactly one matching terminal trace marker" in (
        _repeated_clean_exit_evidence_errors(
            result=result, trace=trace[:1], events=events,
            invocations=invocations,
        )
    )


def test_current_repeated_clean_exit_requires_successful_completion_records() -> None:
    result = {
        "agent_invocations": 8, "return_code": 0, "transport": "claude",
        "metrics": {"primitive_actions": 0},
    }
    trace = [{
        "type": "episode_truncated",
        "reason": "native_agent_repeated_clean_exit",
    }]
    events: list[dict[str, object]] = [
        {"type": "result", "subtype": "success", "is_error": False}
        for _ in range(8)
    ]
    invocations: list[dict[str, object]] = []
    for index in range(1, 9):
        invocations.extend((
            {
                "record_type": "start",
                "invocation": index,
                "epoch_seconds": float(index),
            },
            {
                "record_type": "complete",
                "invocation": index,
                "epoch_seconds": float(index) + 0.5,
                "return_code": 0,
                "before_actions": 0,
                "after_actions": 0,
                "action_delta": 0,
                "controller_finished": False,
                "termination": None,
            },
        ))
    assert _repeated_clean_exit_evidence_errors(
        result=result, trace=trace, events=events, invocations=invocations,
    ) == []
    invocations[-1]["return_code"] = 1
    assert "clean exit tail contains an unsuccessful invocation" in (
        _repeated_clean_exit_evidence_errors(
            result=result, trace=trace, events=events, invocations=invocations,
        )
    )
    invocations[-1]["return_code"] = 0
    invocations[-1]["controller_finished"] = True
    invocations[-1]["termination"] = "died"
    assert "clean exit tail contains a controller terminal state" in (
        _repeated_clean_exit_evidence_errors(
            result=result, trace=trace, events=events, invocations=invocations,
        )
    )


def test_recovered_rate_limit_does_not_pollute_clean_exit_tail() -> None:
    result = {
        "agent_invocations": 10, "return_code": 0, "transport": "codex",
        "metrics": {"primitive_actions": 0},
    }
    trace = [{
        "type": "episode_truncated",
        "reason": "native_agent_repeated_clean_exit",
    }]
    events: list[dict[str, object]] = [
        {"type": "turn.completed"},
        {"type": "turn.failed", "error": "rate limit exceeded"},
        *({"type": "turn.completed"} for _ in range(8)),
    ]
    invocations: list[dict[str, object]] = []
    for index in range(1, 11):
        invocations.extend((
            {
                "record_type": "start",
                "invocation": index,
                "epoch_seconds": float(index),
            },
            {
                "record_type": "complete",
                "invocation": index,
                "epoch_seconds": float(index) + 0.5,
                "return_code": 1 if index == 2 else 0,
                "before_actions": 0,
                "after_actions": 0,
                "action_delta": 0,
                "controller_finished": False,
                "termination": None,
            },
        ))
    assert _repeated_clean_exit_evidence_errors(
        result=result, trace=trace, events=events, invocations=invocations,
    ) == []


def test_extracts_yippee_game_prompt(tmp_path: Path) -> None:
    source = tmp_path / "system_prompts.py"
    source.write_text(
        "def _register(*args): pass\n"
        "_register('nethack_wiki', 'guide\\n{actions}\\nRESPONSE_INSTRUCTIONS')\n"
    )
    assert _extract_yippee_game_doc(source, "north") == "guide\nnorth"


def test_game_prompt_corrects_reference_character_and_interface(tmp_path: Path) -> None:
    source = tmp_path / "system_prompts.py"
    source.write_text(
        "def _register(*args): pass\n"
        "_register('nethack_wiki', '''You are playing val-hum-neu-fem.\n"
        "Neutral Valkyries benefit from wishing for artifact items unavailable to lawful characters.\n"
        "* The \"?\" character is NOT available. When the game shows \"[d or ?*]\", you must pick an item letter directly (e.g. \"d\") or use \"*\" to see all items. Do NOT send \"?\".\n"
        "* Extended commands prefixed with \"#\" are NOT supported (e.g. \"#quit\", \"#pray\"). Use the named action instead (e.g. \"pray\", \"quit\").\n"
        "* When the message ends with --More--, you MUST respond with \"more\" to dismiss it before any other command will work. --More-- appears when the game has more text to display, commonly during combat (multiple hits), when descending/ascending stairs, and when several events happen at once.\n"
        "{actions}\nRESPONSE_INSTRUCTIONS''')\n"
    )
    text = _extract_yippee_game_doc(source, "north")
    assert "lawful dwarf Valkyrie" in text
    assert 'The "?" and "*" printable responses are available' in text
    assert 'Printable "#" is available' in text
    assert "automatically dismisses --More--" in text
    assert "val-hum-neu-fem" not in text
    assert "you MUST respond" not in text


def test_real_challenge_controller_exposes_yippee_surface(tmp_path: Path) -> None:
    pytest.importorskip("nle")
    from nethack_llm.nethack_v4_challenge import ChallengeNetHackController

    controller = ChallengeNetHackController(
        seed=(17, 17), trace_path=tmp_path / "trace.jsonl",
        max_primitive_actions=10_000,
    )
    try:
        assert controller.backend_manifest["gym_id"] == "NetHackChallenge-v0"
        actions = {row["action"] for row in controller.legal_actions()}
        assert all(chr(value) in actions for value in range(32, 127))
        assert {"confirm", "more", "pray", "travel"}.issubset(actions)
        controller.reset()
        observation = controller.observe()
        assert observation["ascii_screen"].count("\n") == 20
        assert "player_position" in observation
        assert "cursor_position" in observation
        assert "visible_entities" in observation
        before = controller.metrics["primitive_actions"]
        with pytest.raises(ValueError, match="invalid NetHack action"):
            controller.step("not-a-real-nethack-action")
        controller.step(">")
        assert controller.metrics["primitive_actions"] > before
        manual = [
            json.loads(line)
            for line in (tmp_path / "trace.jsonl").read_text().splitlines()
            if json.loads(line).get("type") == "primitive_action"
            and not json.loads(line).get("automatic")
        ]
        assert [row["decision_id"] for row in manual] == [1]
    finally:
        controller.close()


def test_challenge_controller_rejects_crashing_unreachable_travel_confirm(
    tmp_path: Path, monkeypatch,
) -> None:
    from nethack_llm.nethack_v4_challenge import ChallengeNetHackController

    controller = object.__new__(ChallengeNetHackController)
    controller._started = True
    controller._finished = False
    controller._invalid_actions = 0
    controller.trace_path = tmp_path / "trace.jsonl"
    monkeypatch.setattr(
        controller, "_message", lambda: "unexplored (no travel path)",
    )

    with pytest.raises(ValueError, match="refusing travel confirmation"):
        controller.step("confirm", request_id=17)

    assert controller._invalid_actions == 1
    event = json.loads(controller.trace_path.read_text().strip())
    assert event == {
        "action": "confirm",
        "epoch_seconds": event["epoch_seconds"],
        "reason": "travel target has no path",
        "request_id": 17,
        "type": "action_rejected",
    }


def test_challenge_controller_rejects_crashing_repeated_flee_wait(
    tmp_path: Path, monkeypatch,
) -> None:
    from collections import deque
    from nethack_llm.nethack_v4_challenge import ChallengeNetHackController

    controller = object.__new__(ChallengeNetHackController)
    controller._started = True
    controller._finished = False
    controller._invalid_actions = 0
    controller.trace_path = tmp_path / "trace.jsonl"
    controller._recent = deque(
        ({"request": "search"} for _ in range(4)), maxlen=8,
    )
    monkeypatch.setattr(controller, "_message", lambda: "The bat turns to flee.")
    monkeypatch.setattr(
        controller,
        "_status",
        lambda: {"hitpoints": 6, "max_hitpoints": 18},
    )

    with pytest.raises(ValueError, match="refusing another passive turn"):
        controller.step("search", request_id=238)

    assert controller._invalid_actions == 1
    event = json.loads(controller.trace_path.read_text().strip())
    assert event["type"] == "action_rejected"
    assert event["action"] == "search"
    assert event["request_id"] == 238
    assert event["reason"] == (
        "passive turn after repeated fleeing-monster waits"
    )


def test_challenge_controller_flee_wait_guard_is_narrow(
    tmp_path: Path, monkeypatch,
) -> None:
    from collections import deque
    from nethack_llm.nethack_v4_challenge import ChallengeNetHackController

    controller = object.__new__(ChallengeNetHackController)
    controller._started = True
    controller._finished = False
    controller._invalid_actions = 0
    controller._actions = 4
    controller._decision_count = 4
    controller._recent = deque(
        ({"request": "search"} for _ in range(4)), maxlen=8,
    )
    controller.trace_path = tmp_path / "trace.jsonl"
    controller._value_to_index = {ord("h"): 0}
    controller._name_to_index = {"west": 0}
    monkeypatch.setattr(controller, "_message", lambda: "The bat turns to flee.")
    monkeypatch.setattr(
        controller,
        "_status",
        lambda: {"hitpoints": 6, "max_hitpoints": 18},
    )
    def entered_native_step(*_args, **_kwargs):
        raise RuntimeError("entered native step")

    monkeypatch.setattr(controller, "_environment_step", entered_native_step)

    with pytest.raises(RuntimeError, match="entered native step"):
        controller.step("west", request_id=238)
    assert controller._invalid_actions == 0


def test_v4_runner_writes_eligible_challenge_result(tmp_path: Path) -> None:
    pytest.importorskip("nle")
    executable = tmp_path / "fake-codex"
    executable.write_text(
        "#!/bin/sh\n"
        "if [ \"${1:-}\" = --version ]; then echo fake-codex-1; exit 0; fi\n"
        "cat >/dev/null\n"
        "./nh.sh reset\n"
        "./nh.sh quit\n"
        "./nh.sh yes\n"
        "printf '%s\\n' '{\"thread_id\":\"fake-session\"}'\n"
    )
    executable.chmod(0o700)
    prompt_source = tmp_path / "system_prompts.py"
    prompt_source.write_text(
        "def _register(*args): pass\n"
        "_register('nethack_wiki', 'guide\\n{actions}\\nRESPONSE_INSTRUCTIONS')\n"
    )
    inventory = tmp_path / "inventory"
    inventory.mkdir()
    initialize_registries(inventory)
    output = tmp_path / "game"

    args = SimpleNamespace(
        output_dir=str(output),
        inventory=str(inventory),
        transport="codex",
        model="fake-model",
        model_tag="fake",
        seed_core=23,
        seed_disp=23,
        checkpoint=0,
        repetition=0,
        episode_id="checkpoint_000_train_valkyrie_r0",
        agent_executable=str(executable),
        source_commit="a" * 40,
        game_prompt_source=str(prompt_source),
        max_primitive_actions=10_000,
        game_wall_seconds=0,
    )

    assert _run(args) == 0
    result = json.loads((output / "result.json").read_text())
    assert result["environment"]["gym_id"] == "NetHackChallenge-v0"
    assert result["termination"] == "quit"
    assert result["eligibility"]["eligible_for_checkpoint"] is True
    assert result["metrics"]["primitive_actions"] == 2


def test_independent_verifier_ignores_producer_eligibility_claim(tmp_path: Path) -> None:
    pytest.importorskip("nle")
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    source_commit = "d" * 40
    config = {
        "unit_prefix": "test-nhv4", "models": {"fake": ["codex", "fake-model"]},
        "games_per_checkpoint": 10, "character": "val-dwa-law-fem",
        "seed_schedule": {"base_seed": 0}, "max_primitive_actions": 10_000,
        "game_wall_seconds": 0, "source_commit": source_commit,
        "attempt_layout_version": 1,
    }
    (campaign / "campaign.json").write_text(json.dumps(config))
    inventory = campaign / "fake" / "checkpoints" / "checkpoint_000" / "inventory"
    inventory.mkdir(parents=True)
    initialize_registries(inventory)
    reservation = reserve_attempt(
        campaign=campaign, model_tag="fake", checkpoint=0, repetition=0, batch="test",
    )
    output = Path(reservation["output"])
    executable = tmp_path / "fake-codex"
    executable.write_text(
        "#!/bin/sh\n"
        "if [ \"${1:-}\" = --version ]; then echo fake-codex-1; exit 0; fi\n"
        "cat >/dev/null\n./nh.sh reset >/dev/null\n./nh.sh quit >/dev/null\n"
        "./nh.sh yes >/dev/null\n"
        "printf '%s\\n' '{\"thread_id\":\"fake-session\"}'\n"
    )
    executable.chmod(0o700)
    prompt_source = tmp_path / "system_prompts.py"
    prompt_source.write_text(
        "def _register(*args): pass\n"
        "_register('nethack_wiki', 'guide\\n{actions}\\nRESPONSE_INSTRUCTIONS')\n"
    )
    args = SimpleNamespace(
        output_dir=str(output), inventory=str(inventory), transport="codex",
        model="fake-model", model_tag="fake", seed_core=0, seed_disp=0,
        checkpoint=0, repetition=0,
        episode_id="checkpoint_000_train_valkyrie_r0",
        agent_executable=str(executable), source_commit=source_commit,
        game_prompt_source=str(prompt_source), max_primitive_actions=10_000,
        game_wall_seconds=0,
    )
    assert _run(args) == 0
    result_path = output / "result.json"
    result = json.loads(result_path.read_text())
    result["eligibility"] = {
        "eligible_for_checkpoint": False, "reason": "malicious producer claim",
    }
    result_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    artifacts_path = output / "artifact_manifest.json"
    artifacts = json.loads(artifacts_path.read_text())
    artifacts["result.json"] = hashlib.sha256(result_path.read_bytes()).hexdigest()
    artifacts_path.write_text(json.dumps(artifacts, indent=2, sort_keys=True) + "\n")

    receipt = verify_game_attempt(
        campaign=campaign, model_tag="fake", checkpoint=0, repetition=0,
        attempt=output,
    )
    assert receipt["eligible"] is True, receipt
    assert receipt["producer_eligibility"]["eligible_for_checkpoint"] is False

    dispatch_path = output / "dispatch.json"
    dispatch = json.loads(dispatch_path.read_text())
    dispatch["host_retry_disposition"] = {
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(output.parent / "attempt_000"),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": result["seed_sha256"],
        "authorized_successor_attempt_id": output.name,
        "evidence_sha256": {name: "e" * 64 for name in (
            "agent_events.jsonl", "agent_invocations.jsonl", "dispatch.json",
            "game_trace.jsonl", "launch_manifest.json", "nh_http_trace.jsonl",
            "state.json",
        )},
        "attempt_manifest_sha256": "m" * 64,
        "authorization_path": "/var/lib/nethack-v4-retry-dispositions/fake.json",
        "authorization_sha256": "a" * 64,
    }
    dispatch_path.write_text(json.dumps(dispatch, indent=2, sort_keys=True) + "\n")
    launch_path = output / "launch_manifest.json"
    launch = json.loads(launch_path.read_text())
    launch["dispatch_sha256"] = hashlib.sha256(dispatch_path.read_bytes()).hexdigest()
    launch_path.write_text(json.dumps(launch, indent=2, sort_keys=True) + "\n")
    artifacts = json.loads(artifacts_path.read_text())
    artifacts["dispatch.json"] = hashlib.sha256(dispatch_path.read_bytes()).hexdigest()
    artifacts["launch_manifest.json"] = hashlib.sha256(launch_path.read_bytes()).hexdigest()
    artifacts_path.write_text(json.dumps(artifacts, indent=2, sort_keys=True) + "\n")
    receipt = verify_game_attempt(
        campaign=campaign, model_tag="fake", checkpoint=0, repetition=0,
        attempt=output,
    )
    assert receipt["eligible"] is False
    assert any(
        "does not match root authorization" in error for error in receipt["errors"]
    )


def test_independent_verifier_scores_reset_only_clean_exit(tmp_path: Path) -> None:
    pytest.importorskip("nle")
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    source_commit = "e" * 40
    config = {
        "unit_prefix": "test-nhv4", "models": {"fake": ["codex", "fake-model"]},
        "games_per_checkpoint": 10, "character": "val-dwa-law-fem",
        "seed_schedule": {"base_seed": 0}, "max_primitive_actions": 10_000,
        "game_wall_seconds": 0, "source_commit": source_commit,
        "attempt_layout_version": 1,
    }
    (campaign / "campaign.json").write_text(json.dumps(config))
    inventory = campaign / "fake" / "checkpoints" / "checkpoint_000" / "inventory"
    inventory.mkdir(parents=True)
    initialize_registries(inventory)
    output = Path(reserve_attempt(
        campaign=campaign, model_tag="fake", checkpoint=0, repetition=0,
        batch="test",
    )["output"])
    executable = tmp_path / "fake-codex"
    executable.write_text(
        "#!/bin/sh\n"
        "if [ \"${1:-}\" = --version ]; then echo fake-codex-1; exit 0; fi\n"
        "cat >/dev/null\n"
        "if [ ! -e .reset-done ]; then ./nh.sh reset >/dev/null; : > .reset-done; fi\n"
        "printf '%s\\n' '{\"type\":\"turn.completed\",\"thread_id\":\"fake-session\"}'\n"
    )
    executable.chmod(0o700)
    prompt_source = tmp_path / "system_prompts.py"
    prompt_source.write_text(
        "def _register(*args): pass\n"
        "_register('nethack_wiki', 'guide\\n{actions}\\nRESPONSE_INSTRUCTIONS')\n"
    )
    args = SimpleNamespace(
        output_dir=str(output), inventory=str(inventory), transport="codex",
        model="fake-model", model_tag="fake", seed_core=0, seed_disp=0,
        checkpoint=0, repetition=0,
        episode_id="checkpoint_000_train_valkyrie_r0",
        agent_executable=str(executable), source_commit=source_commit,
        game_prompt_source=str(prompt_source), max_primitive_actions=10_000,
        game_wall_seconds=0,
    )

    assert _run(args) == 0
    result = json.loads((output / "result.json").read_text())
    assert result["termination"] == "native_agent_repeated_clean_exit"
    assert result["metrics"]["primitive_actions"] == 0
    receipt = verify_game_attempt(
        campaign=campaign, model_tag="fake", checkpoint=0, repetition=0,
        attempt=output,
    )
    assert receipt["eligible"] is True, receipt


def test_v4_runner_repeats_start_prompt_until_reset(tmp_path: Path) -> None:
    pytest.importorskip("nle")
    executable = tmp_path / "fake-codex"
    executable.write_text(
        "#!/bin/sh\n"
        "if [ \"${1:-}\" = --version ]; then echo fake-codex-1; exit 0; fi\n"
        "prompt=$(cat)\n"
        "if [ ! -e .planning-exit ]; then\n"
        "  : > .planning-exit\n"
        "  printf '%s\\n' '{\"thread_id\":\"fake-session\"}'\n"
        "  exit 0\n"
        "fi\n"
        "printf '%s' \"$prompt\" > second_prompt.txt\n"
        "./nh.sh reset\n"
        "./nh.sh quit\n"
        "./nh.sh yes\n"
        "printf '%s\\n' '{\"thread_id\":\"fake-session\"}'\n"
    )
    executable.chmod(0o700)
    prompt_source = tmp_path / "system_prompts.py"
    prompt_source.write_text(
        "def _register(*args): pass\n"
        "_register('nethack_wiki', 'guide\\n{actions}\\nRESPONSE_INSTRUCTIONS')\n"
    )
    inventory = tmp_path / "inventory"
    inventory.mkdir()
    initialize_registries(inventory)
    output = tmp_path / "game"
    args = SimpleNamespace(
        output_dir=str(output), inventory=str(inventory), transport="codex",
        model="fake-model", model_tag="fake", seed_core=29, seed_disp=29,
        checkpoint=0, repetition=0,
        episode_id="checkpoint_000_train_valkyrie_r0",
        agent_executable=str(executable), source_commit="b" * 40,
        game_prompt_source=str(prompt_source), max_primitive_actions=10_000,
        game_wall_seconds=0,
    )

    assert _run(args) == 0
    result = json.loads((output / "result.json").read_text())
    assert result["agent_invocations"] == 2
    assert result["termination"] == "quit"
    assert result["eligibility"]["eligible_for_checkpoint"] is True
    assert "Start with ./nh.sh reset" in (
        output / "workspace" / "second_prompt.txt"
    ).read_text()


def test_v4_runner_resumes_same_claude_session_after_explicit_429(
    tmp_path: Path,
) -> None:
    pytest.importorskip("nle")
    executable = tmp_path / "fake-claude"
    executable.write_text(
        "#!/bin/sh\n"
        "if [ \"${1:-}\" = --version ]; then echo fake-claude-1; exit 0; fi\n"
        "cat >/dev/null\n"
        "if [ ! -e .rate-limited ]; then\n"
        "  : > .rate-limited\n"
        "  ./nh.sh reset\n"
        "  ./nh.sh east\n"
        "  printf '%s\\n' '{\"type\":\"system\",\"subtype\":\"api_retry\",\"error_status\":429}'\n"
        "  printf '%s\\n' '{\"session_id\":\"claude-session\",\"terminal_reason\":\"api_error\",\"error\":\"rate_limit\"}'\n"
        "  exit 1\n"
        "fi\n"
        "./nh.sh quit\n"
        "./nh.sh yes\n"
        "printf '%s\\n' '{\"session_id\":\"claude-session\",\"terminal_reason\":\"success\"}'\n"
    )
    executable.chmod(0o700)
    prompt_source = tmp_path / "system_prompts.py"
    prompt_source.write_text(
        "def _register(*args): pass\n"
        "_register('nethack_wiki', 'guide\\n{actions}\\nRESPONSE_INSTRUCTIONS')\n"
    )
    inventory = tmp_path / "inventory"
    inventory.mkdir()
    initialize_registries(inventory)
    output = tmp_path / "game"
    args = SimpleNamespace(
        output_dir=str(output), inventory=str(inventory), transport="claude",
        model="fake-model", model_tag="fake", seed_core=31, seed_disp=31,
        checkpoint=0, repetition=0,
        episode_id="checkpoint_000_train_valkyrie_r0",
        agent_executable=str(executable), source_commit="c" * 40,
        game_prompt_source=str(prompt_source), max_primitive_actions=10_000,
        game_wall_seconds=0, rate_limit_backoff_seconds=0,
    )

    assert _run(args) == 0
    result = json.loads((output / "result.json").read_text())
    assert result["agent_invocations"] == 2
    assert result["termination"] == "quit"
    assert result["eligibility"]["eligible_for_checkpoint"] is True
    recoveries = [
        json.loads(line)
        for line in (output / "agent_recoveries.jsonl").read_text().splitlines()
    ]
    backoff = next(
        row for row in recoveries if row["type"] == "explicit_rate_limit_backoff"
    )
    assert backoff["session_id_sha256"]
    assert result["rate_limit_recoveries"] == 1


def test_recovered_rate_limit_resets_consecutive_clean_exit_counter(
    tmp_path: Path,
) -> None:
    pytest.importorskip("nle")
    executable = tmp_path / "fake-codex"
    executable.write_text(
        "#!/bin/sh\n"
        "if [ \"${1:-}\" = --version ]; then echo fake-codex-1; exit 0; fi\n"
        "cat >/dev/null\n"
        "n=0; [ ! -f .calls ] || n=$(cat .calls); n=$((n + 1)); echo $n > .calls\n"
        "printf '%s\\n' '{\"type\":\"thread.started\",\"thread_id\":\"fake-session\"}'\n"
        "if [ \"$n\" -eq 1 ]; then\n"
        "  ./nh.sh reset >/dev/null; ./nh.sh east >/dev/null\n"
        "  printf '%s\\n' '{\"type\":\"turn.completed\"}'\n"
        "elif [ \"$n\" -eq 2 ]; then\n"
        "  printf '%s\\n' '{\"type\":\"turn.failed\",\"error\":{\"message\":\"rate limit exceeded\"}}'\n"
        "  exit 1\n"
        "else\n"
        "  printf '%s\\n' '{\"type\":\"turn.completed\"}'\n"
        "fi\n"
    )
    executable.chmod(0o700)
    prompt_source = tmp_path / "system_prompts.py"
    prompt_source.write_text(
        "def _register(*args): pass\n"
        "_register('nethack_wiki', 'guide\\n{actions}\\nRESPONSE_INSTRUCTIONS')\n"
    )
    inventory = tmp_path / "inventory"
    inventory.mkdir()
    initialize_registries(inventory)
    output = tmp_path / "game"
    args = SimpleNamespace(
        output_dir=str(output), inventory=str(inventory), transport="codex",
        model="fake-model", model_tag="fake", seed_core=37, seed_disp=37,
        checkpoint=0, repetition=0,
        episode_id="checkpoint_000_train_valkyrie_r0",
        agent_executable=str(executable), source_commit="e" * 40,
        game_prompt_source=str(prompt_source), max_primitive_actions=10_000,
        game_wall_seconds=0, rate_limit_backoff_seconds=0,
    )

    assert _run(args) == 0
    result = json.loads((output / "result.json").read_text())
    assert result["agent_invocations"] == 10
    assert result["rate_limit_recoveries"] == 1
    assert result["termination"] == "native_agent_repeated_clean_exit"
    assert result["eligibility"] == {
        "eligible_for_checkpoint": True,
        "reason": "scored_agent_terminal",
    }
    invocation_rows = [
        json.loads(line)
        for line in (output / "agent_invocations.jsonl").read_text().splitlines()
    ]
    completions = [
        row for row in invocation_rows if row.get("record_type") == "complete"
    ]
    assert len(completions) == 10
    assert completions[1]["return_code"] == 1
    assert all(row["return_code"] == 0 for row in completions[-8:])
    assert all(row["action_delta"] == 0 for row in completions[-8:])


def test_campaign_has_five_models_and_ten_shared_seeds(tmp_path: Path) -> None:
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"train_seed_pairs": [[i, i + 1] for i in range(10)]}))
    root = tmp_path / "campaign"

    class Args:
        run_root = str(root)
        seed_profile = str(profile)
        source_commit = "a" * 40

    assert _init(Args()) == 0
    config = json.loads((root / "campaign.json").read_text())
    assert set(config["models"]) == {"sol", "luna", "opus5", "opus48", "sonnet5"}
    assert config["seed_pairs_checkpoint_000"] == [[i, i] for i in range(10)]
    assert config["seed_schedule"] == {
        "formula": "checkpoint * games_per_checkpoint + repetition",
        "base_seed": 0,
        "core_equals_display": True,
    }
    assert config["replacement_seed_policy"] == {
        "mode": "same_seed",
        "grandfathered_different_seed_slots": [],
        "requires_fresh_attempt_workspace": True,
        "prior_attempt_visible_to_actor": False,
    }
    assert config["replacement_seeds"] == {}
    assert config["splits"] == ["train"]
    assert config["max_primitive_actions"] == 10_000
    assert config["game_wall_seconds"] == 0
    assert config["unit_prefix"] == "meta-icl-nhv4"
    for tag in config["models"]:
        inventory = root / tag / "checkpoints" / "checkpoint_000" / "inventory"
        assert (inventory / "meta" / "failures.json").is_file()
        assert (inventory / "meta" / "artifacts.json").is_file()


def test_campaign_records_isolated_host_limits(tmp_path: Path) -> None:
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"train_seed_pairs": [[i, i + 1] for i in range(10)]}))
    root = tmp_path / "campaign"

    class Args:
        run_root = str(root)
        seed_profile = str(profile)
        source_commit = "b" * 40
        max_primitive_actions = 10_000
        game_wall_seconds = 7_200
        unit_prefix = "meta-icl-nhcap2h"
        systemd_slice = "nethack-v4-cap2h.slice"
        guard_unit = "meta-icl-nethack-v4-cap2h-diskguard-500g.service"
        worker_cpu_quota_percent = 800
        worker_memory_max = "24G"

    assert _init(Args()) == 0
    config = json.loads((root / "campaign.json").read_text())
    assert config["max_primitive_actions"] == 10_000
    assert config["game_wall_seconds"] == 7_200
    assert config["unit_prefix"] == "meta-icl-nhcap2h"
    assert config["systemd_slice"] == "nethack-v4-cap2h.slice"
