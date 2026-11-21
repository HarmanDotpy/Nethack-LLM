from __future__ import annotations

import json
import hashlib
from pathlib import Path
import subprocess

import pytest

from nethack_llm.nethack_v4_campaign import (
    _atomic_copy_tree,
    _checkpoint_bounds,
    _resolve_attempts,
    _result_eligibility,
    _select_champion,
    _summary,
    _unit_is_active_or_unknown,
)
from nethack_llm.nethack_v4_attempts import (
    HOST_RETRY_REQUIRED_EVIDENCE,
    VERIFICATION_POLICY_VERSION,
    VERIFICATION_SCHEMA,
    _attempt_manifest_sha256,
    _is_attested_synchronized_local_sigterm,
    _is_bounded_claude_stats_poll,
    _is_completed_claude_server_probe,
    _is_stopped_server_loss_result,
    expected_verifier_source_sha256,
    load_host_retry_disposition,
    reserve_attempt,
)


def _make_synchronized_sigterm_attempt(
    root: Path, repetition: int, finished_at: float,
) -> tuple[Path, dict]:
    attempt = root / f"train_{repetition}" / "attempts" / "attempt_001"
    attempt.mkdir(parents=True)
    seed_sha256 = f"{repetition + 1:064x}"
    metrics = {
        "primitive_actions": 100 + repetition,
        "died": False,
        "ascended": False,
        "escaped": False,
        "quit": False,
    }
    files = {
        "dispatch.json": json.dumps({
            "campaign": "/campaign", "checkpoint": 74,
            "model_tag": "sol", "repetition": repetition,
        }),
        "launch_manifest.json": json.dumps({
            "checkpoint": 74, "model_tag": "sol", "seed_sha256": seed_sha256,
        }),
        "state.json": json.dumps({
            "phase": "finished", "termination": "native_agent_process_failure",
            "outcome": "truncated", "metrics": metrics,
        }),
        "agent_invocations.jsonl": json.dumps({
            "record_type": "complete", "return_code": 143,
            "action_delta": 100 + repetition, "controller_finished": False,
            "termination": None, "epoch_seconds": finished_at,
        }) + "\n",
        "agent_events.jsonl": json.dumps({
            "type": "item.completed",
            "item": {"type": "command_execution", "status": "completed"},
        }) + "\n",
        "game_trace.jsonl": json.dumps({
            "type": "episode_truncated", "reason": "native_agent_process_failure",
        }) + "\n",
        "nh_http_trace.jsonl": "http\n",
    }
    for name, value in files.items():
        (attempt / name).write_text(value)
    result = {
        "seed_sha256": seed_sha256,
        "termination": "native_agent_process_failure",
        "return_code": 143,
        "metrics": metrics,
        "workspace_seal": {
            "manifest_quiesced": True, "remaining_descendants": [],
        },
    }
    (attempt / "result.json").write_text(json.dumps(result))
    peer = {
        "attempt": str(attempt.resolve()),
        "seed_sha256": seed_sha256,
        "result_sha256": hashlib.sha256(
            (attempt / "result.json").read_bytes()
        ).hexdigest(),
        "evidence_sha256": {
            name: hashlib.sha256((attempt / name).read_bytes()).hexdigest()
            for name in HOST_RETRY_REQUIRED_EVIDENCE
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
    }
    return attempt, peer


def test_synchronized_local_sigterm_requires_exact_cohort(tmp_path: Path) -> None:
    made = [
        _make_synchronized_sigterm_attempt(tmp_path, repetition, 1000 + repetition)
        for repetition in range(3)
    ]
    attempt, current = made[0]
    row = {
        "processes_quiescent": True,
        "synchronized_local_sigterm_cohort": [peer for _, peer in made],
    }
    assert _is_attested_synchronized_local_sigterm(
        attempt, row, expected_seed_sha256=current["seed_sha256"],
    )

    row["synchronized_local_sigterm_cohort"] = [current]
    assert not _is_attested_synchronized_local_sigterm(
        attempt, row, expected_seed_sha256=current["seed_sha256"],
    )

    row["synchronized_local_sigterm_cohort"] = [peer for _, peer in made]
    last_attempt, last_peer = made[-1]
    invocations = json.loads((last_attempt / "agent_invocations.jsonl").read_text())
    invocations["epoch_seconds"] = 1010
    (last_attempt / "agent_invocations.jsonl").write_text(json.dumps(invocations) + "\n")
    last_peer["evidence_sha256"]["agent_invocations.jsonl"] = hashlib.sha256(
        (last_attempt / "agent_invocations.jsonl").read_bytes()
    ).hexdigest()
    last_peer["attempt_manifest_sha256"] = _attempt_manifest_sha256(last_attempt)
    assert not _is_attested_synchronized_local_sigterm(
        attempt, row, expected_seed_sha256=current["seed_sha256"],
    )


def _result(score: int, actions: int, depth: int, termination: str) -> dict:
    return {
        "metrics": {
            "max_score": score,
            "primitive_actions": actions,
            "max_depth": depth,
        },
        "termination": termination,
    }


def test_summary_uses_raw_max_score() -> None:
    value = _summary(0, [
        _result(100, 40, 2, "died"),
        _result(300, 60, 4, "died"),
    ])
    assert value["raw_score_mean"] == 200
    assert value["raw_score_max"] == 300
    assert value["primitive_actions_total"] == 100
    assert value["max_depth_max"] == 4


def test_checkpoint_bounds_support_successor_campaign() -> None:
    assert _checkpoint_bounds({
        "start_checkpoint": 21,
        "final_checkpoint": 40,
        "checkpoints": list(range(21, 41)),
    }) == (21, 40)
    assert _checkpoint_bounds({"checkpoints": list(range(21))}) == (0, 20)
    with pytest.raises(RuntimeError, match="schedule differs"):
        _checkpoint_bounds({
            "start_checkpoint": 21,
            "final_checkpoint": 40,
            "checkpoints": list(range(21)),
        })


def test_systemd_probe_timeout_is_treated_as_unknown_and_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["systemctl", "is-active"], 30)

    monkeypatch.setattr("nethack_llm.nethack_v4_campaign.subprocess.run", timeout)
    assert _unit_is_active_or_unknown("example.service") is True
    assert _unit_is_active_or_unknown("") is False


def test_champion_changes_only_on_strict_mean_improvement(tmp_path: Path) -> None:
    model = tmp_path / "sol"
    for checkpoint in (0, 1, 2):
        (model / "checkpoints" / f"checkpoint_{checkpoint:03d}" / "inventory").mkdir(
            parents=True
        )
    first = _select_champion(model, 0, {"raw_score_mean": 100})
    tied = _select_champion(model, 1, {"raw_score_mean": 100})
    better = _select_champion(model, 2, {"raw_score_mean": 101})
    assert first["checkpoint"] == 0
    assert tied["checkpoint"] == 0
    assert better["checkpoint"] == 2
    assert json.loads((model / "champion.json").read_text()) == better


def test_result_eligibility_rejects_infrastructure_truncation(tmp_path: Path) -> None:
    game = tmp_path / "game"
    game.mkdir()
    row = {
        "schema_version": "nethack-yippee-native-agent.v4",
        "environment": {"gym_id": "NetHackChallenge-v0"},
        "native_workspace_binding": {"source_inventory_manifest_sha256": "a" * 64},
        "metrics": {"max_score": 10, "primitive_actions": 4, "max_depth": 1},
        "termination": "native_agent_process_failure",
        "eligibility": {
            "eligible_for_checkpoint": False,
            "reason": "infrastructure_or_nonterminal:native_agent_process_failure",
        },
    }
    result = game / "result.json"
    result.write_text(json.dumps(row, sort_keys=True))
    (game / "artifact_manifest.json").write_text(json.dumps({
        "result.json": hashlib.sha256(result.read_bytes()).hexdigest(),
    }))
    eligible, reason = _result_eligibility(game, row)
    assert not eligible
    assert "infrastructure" in reason


def test_result_eligibility_accepts_verified_natural_terminal(tmp_path: Path) -> None:
    game = tmp_path / "game"
    game.mkdir()
    row = {
        "schema_version": "nethack-yippee-native-agent.v4",
        "environment": {"gym_id": "NetHackChallenge-v0"},
        "native_workspace_binding": {"source_inventory_manifest_sha256": "a" * 64},
        "metrics": {"max_score": 10, "primitive_actions": 4, "max_depth": 1},
        "termination": "died",
        "eligibility": {"eligible_for_checkpoint": True, "reason": "planned_terminal"},
    }
    result = game / "result.json"
    result.write_text(json.dumps(row, sort_keys=True))
    (game / "artifact_manifest.json").write_text(json.dumps({
        "result.json": hashlib.sha256(result.read_bytes()).hexdigest(),
    }))
    assert _result_eligibility(game, row) == (True, "eligible")


def test_result_eligibility_uses_campaign_action_ceiling(tmp_path: Path) -> None:
    game = tmp_path / "game"
    game.mkdir()
    row = {
        "schema_version": "nethack-yippee-native-agent.v4",
        "environment": {"gym_id": "NetHackChallenge-v0"},
        "native_workspace_binding": {"source_inventory_manifest_sha256": "a" * 64},
        "metrics": {"max_score": 10, "primitive_actions": 25_000, "max_depth": 1},
        "termination": "died",
        "eligibility": {"eligible_for_checkpoint": True, "reason": "planned_terminal"},
    }
    result = game / "result.json"
    result.write_text(json.dumps(row, sort_keys=True))
    (game / "artifact_manifest.json").write_text(json.dumps({
        "result.json": hashlib.sha256(result.read_bytes()).hexdigest(),
    }))
    assert not _result_eligibility(game, row)[0]
    assert _result_eligibility(game, row, max_primitive_actions=50_000) == (
        True, "eligible",
    )


def test_atomic_tree_publication_never_merges_with_existing(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "value").write_text("complete")
    destination = tmp_path / "published"
    _atomic_copy_tree(source, destination)
    assert (destination / "value").read_text() == "complete"
    try:
        _atomic_copy_tree(source, destination)
    except RuntimeError as exc:
        assert "already exists" in str(exc)
    else:
        raise AssertionError("atomic publication overwrote an accepted tree")


def test_resolver_selects_only_independently_verified_attempt(
    tmp_path: Path, monkeypatch,
) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    (campaign / "campaign.json").write_text(json.dumps({
        "unit_prefix": "test", "models": {"sol": ["codex", "model"]},
        "max_infrastructure_attempts": 6,
    }))
    reservation = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
        batch="test",
    )
    attempt = Path(reservation["output"])
    (attempt / "result.json").write_text(json.dumps(_result(10, 4, 1, "died")))
    workspace = attempt / "workspace"
    workspace.mkdir()
    (workspace / "state.txt").write_text("sealed\n")
    workspace_manifest = {
        "state.txt": hashlib.sha256((workspace / "state.txt").read_bytes()).hexdigest()
    }
    workspace_digest = hashlib.sha256(json.dumps(
        workspace_manifest, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
    ).encode()).hexdigest()
    artifacts = {
        "dispatch.json": hashlib.sha256(
            (attempt / "dispatch.json").read_bytes()
        ).hexdigest(),
        "result.json": hashlib.sha256(
            (attempt / "result.json").read_bytes()
        ).hexdigest(),
    }
    artifact_manifest = attempt / "artifact_manifest.json"
    artifact_manifest.write_text(json.dumps(artifacts))

    def fake_verify(**kwargs):
        receipt = {
            "schema_version": VERIFICATION_SCHEMA,
            "verification_policy_version": VERIFICATION_POLICY_VERSION,
            "verifier_source_sha256": expected_verifier_source_sha256(),
            "eligible": True, "retryable": False,
            "classification": "eligible", "errors": [],
            "attempt": str(attempt.resolve()),
            "result_sha256": hashlib.sha256(
                (attempt / "result.json").read_bytes()
            ).hexdigest(),
            "checks": {
                "artifact_manifest_sha256": hashlib.sha256(
                    artifact_manifest.read_bytes()
                ).hexdigest(),
                "final_workspace_manifest_sha256": workspace_digest,
            },
        }
        Path(kwargs["receipt_path"]).parent.mkdir(parents=True, exist_ok=True)
        Path(kwargs["receipt_path"]).write_text(json.dumps(receipt))
        return receipt

    monkeypatch.setattr(
        "nethack_llm.nethack_v4_campaign.verify_game_attempt", fake_verify,
    )
    paths, statuses, launches = _resolve_attempts(
        campaign=campaign, model_tag="sol", checkpoint=0,
    )
    assert paths is None
    assert statuses["train_0"]["state"] == "selected"
    assert set(launches) == set(range(1, 10))


def test_dispatch_only_dead_attempt_is_safe_to_retry(
    tmp_path: Path, monkeypatch,
) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    (campaign / "campaign.json").write_text(json.dumps({
        "unit_prefix": "test", "models": {"sol": ["codex", "model"]},
        "max_infrastructure_attempts": 6,
    }))
    reservation = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
        batch="test",
    )
    dispatch_path = Path(reservation["output"]) / "dispatch.json"
    dispatch = json.loads(dispatch_path.read_text())
    dispatch["reserved_epoch_seconds"] = 1
    dispatch_path.write_text(json.dumps(dispatch))

    class Inactive:
        returncode = 3

    monkeypatch.setattr(
        "nethack_llm.nethack_v4_campaign.subprocess.run",
        lambda *args, **kwargs: Inactive(),
    )
    paths, statuses, launches = _resolve_attempts(
        campaign=campaign, model_tag="sol", checkpoint=0,
    )
    assert paths is None
    assert statuses["train_0"]["classification"] == (
        "retryable_local_prestart_dispatch_failure"
    )
    assert set(launches) == set(range(10))


def test_dead_attempt_with_only_projected_workspace_is_safe_to_retry(
    tmp_path: Path, monkeypatch,
) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    (campaign / "campaign.json").write_text(json.dumps({
        "unit_prefix": "test", "models": {"sol": ["codex", "model"]},
        "max_infrastructure_attempts": 6,
    }))
    reservation = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
        batch="test",
    )
    attempt = Path(reservation["output"])
    dispatch_path = attempt / "dispatch.json"
    dispatch = json.loads(dispatch_path.read_text())
    dispatch["reserved_epoch_seconds"] = 1
    dispatch_path.write_text(json.dumps(dispatch))
    workspace = attempt / "workspace"
    (workspace / ".claude" / "skills").mkdir(parents=True)
    (workspace / ".claude" / "skills" / "projected.txt").write_text("local")

    class Inactive:
        returncode = 3

    monkeypatch.setattr(
        "nethack_llm.nethack_v4_campaign.subprocess.run",
        lambda *args, **kwargs: Inactive(),
    )
    paths, statuses, launches = _resolve_attempts(
        campaign=campaign, model_tag="sol", checkpoint=0,
    )
    assert paths is None
    assert statuses["train_0"]["classification"] == (
        "retryable_local_prestart_dispatch_failure"
    )
    assert set(launches) == set(range(10))


def test_root_disposed_completed_local_failure_is_safe_to_retry(
    tmp_path: Path, monkeypatch,
) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    (campaign / "campaign.json").write_text(json.dumps({
        "unit_prefix": "test", "models": {"sol": ["codex", "model"]},
        "max_infrastructure_attempts": 6,
    }))
    reservation = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
        batch="test",
    )
    attempt = Path(reservation["output"])
    dispatch_path = attempt / "dispatch.json"
    dispatch = json.loads(dispatch_path.read_text())
    dispatch["reserved_epoch_seconds"] = 1
    dispatch_path.write_text(json.dumps(dispatch))
    events_path = attempt / "agent_events.jsonl"
    events_path.write_text(json.dumps({
        "type": "result", "subtype": "success", "is_error": False,
    }) + "\n")

    class Inactive:
        returncode = 3

    monkeypatch.setattr(
        "nethack_llm.nethack_v4_campaign.subprocess.run", lambda *a, **k: Inactive(),
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_campaign.load_host_retry_disposition",
        lambda path, **kwargs: {
            "authorization_path": "/root/disposition.json",
            "authorization_sha256": "a" * 64,
            "authorized_successor_attempt_id": "attempt_002",
        } if path == attempt else None,
    )
    paths, statuses, launches = _resolve_attempts(
        campaign=campaign, model_tag="sol", checkpoint=0,
    )
    assert paths is None
    assert 0 in launches
    assert statuses["train_0"] == {
        "state": "retry_authorized",
        "prior_attempt": "attempt_001",
        "classification": "retryable_host_disposed_local_failure",
        "disposition_path": "/root/disposition.json",
        "disposition_sha256": "a" * 64,
    }


def test_root_disposed_ineligible_result_is_safe_to_retry(
    tmp_path: Path, monkeypatch,
) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    (campaign / "campaign.json").write_text(json.dumps({
        "unit_prefix": "test", "models": {"sol": ["codex", "model"]},
        "max_infrastructure_attempts": 6,
    }))
    reservation = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
        batch="test",
    )
    attempt = Path(reservation["output"])
    (attempt / "result.json").write_text("{}\n")
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_campaign.verify_game_attempt",
        lambda **kwargs: {
            "eligible": False,
            "retryable": False,
            "classification": "terminal_ineligible",
            "errors": [],
        },
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_campaign.load_host_retry_disposition",
        lambda path, **kwargs: {
            "authorization_path": "/root/disposition.json",
            "authorization_sha256": "a" * 64,
            "authorized_successor_attempt_id": "attempt_002",
        } if path == attempt else None,
    )

    paths, statuses, launches = _resolve_attempts(
        campaign=campaign, model_tag="sol", checkpoint=0,
    )
    assert paths is None
    assert 0 in launches
    assert statuses["train_0"] == {
        "state": "retry_authorized",
        "prior_attempt": "attempt_001",
        "classification": "retryable_host_disposed_local_failure",
        "disposition_path": "/root/disposition.json",
        "disposition_sha256": "a" * 64,
    }


def test_host_retry_disposition_binds_all_evidence(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": b"invocation\n",
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": b"http\n",
        "state.json": b"state\n",
        "agent_events.jsonl": (
            json.dumps({
                "type": "result", "subtype": "success", "is_error": False,
            }) + "\n"
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    authorization = root / f"{key}.json"
    authorization.write_text(json.dumps({
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
    }))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="x" * 64,
    ) is None
    incomplete = json.loads(authorization.read_text())
    incomplete["evidence_sha256"].pop("agent_events.jsonl")
    authorization.write_text(json.dumps(incomplete))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None
    complete = {**incomplete, "evidence_sha256": {
        relative: hashlib.sha256(contents).hexdigest()
        for relative, contents in evidence.items()
    }}
    authorization.write_text(json.dumps(complete))
    (attempt / "state.json").write_text("changed\n")
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_attempt_manifest_accepts_only_internal_file_symlinks(tmp_path: Path) -> None:
    attempt = tmp_path / "attempt_001"
    target = attempt / "runtime" / "packages" / "codex"
    link = attempt / "runtime" / "tmp" / "apply_patch"
    target.parent.mkdir(parents=True)
    link.parent.mkdir(parents=True)
    target.write_bytes(b"codex")
    link.symlink_to(target)

    digest = _attempt_manifest_sha256(attempt)
    assert len(digest) == 64

    outside = tmp_path / "outside"
    outside.write_bytes(b"outside")
    link.unlink()
    link.symlink_to(outside)
    with pytest.raises(RuntimeError, match="unsafe symlink"):
        _attempt_manifest_sha256(attempt)


def test_host_retry_disposition_accepts_sealed_local_inactivity(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    result = {
        "termination": "native_agent_inactivity_limit",
        "workspace_seal": {
            "manifest_quiesced": True,
            "remaining_descendants": [],
        },
    }
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": b"invocation\n",
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": b"http\n",
        "state.json": b"state\n",
        "agent_events.jsonl": (
            json.dumps({
                "type": "item.completed",
                "item": {"type": "command_execution"},
            }) + "\n"
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    result_path = attempt / "result.json"
    result_path.write_text(json.dumps(result))
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    (root / f"{key}.json").write_text(json.dumps({
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "local_inactivity_retry": True,
        "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
    }))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )

    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None


def test_host_retry_disposition_accepts_provider_argument_limit_rejection(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    result = {
        "termination": "native_agent_process_failure",
        "workspace_seal": {
            "manifest_quiesced": True,
            "remaining_descendants": [],
        },
    }
    rejection = json.dumps({
        "error": {
            "message": "Invalid 'input[1039].arguments': string too long.",
            "type": "invalid_request_error",
            "param": "input[1039].arguments",
            "code": "string_above_max_length",
        },
    }, indent=2)
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": (
            json.dumps({
                "record_type": "complete",
                "return_code": 1,
                "action_delta": 3,
            }) + "\n"
        ).encode(),
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": b"http\n",
        "state.json": b"state\n",
        "agent_events.jsonl": (
            json.dumps({"type": "error", "message": rejection}) + "\n"
            + json.dumps({
                "type": "turn.failed", "error": {"message": rejection},
            }) + "\n"
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    result_path = attempt / "result.json"
    result_path.write_text(json.dumps(result))
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    (root / f"{key}.json").write_text(json.dumps({
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "provider_argument_limit_retry": True,
        "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
    }))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )

    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None

    changed = json.loads((root / f"{key}.json").read_text())
    changed["evidence_sha256"]["agent_events.jsonl"] = "0" * 64
    (root / f"{key}.json").write_text(json.dumps(changed))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_host_retry_disposition_accepts_sealed_pre_game_inactivity(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    result = {
        "agent_invocations": 1,
        "return_code": -15,
        "session_id_sha256": None,
        "termination": "native_agent_inactivity_limit",
        "metrics": {"primitive_actions": 0},
        "workspace_seal": {
            "manifest_quiesced": True,
            "remaining_descendants": [],
        },
    }
    state = {
        "phase": "finished",
        "termination": "native_agent_inactivity_limit",
        "request_count": 0,
        "reset_count": 0,
        "metrics": {"primitive_actions": 0},
    }
    events = [
        {"type": "thread.started", "thread_id": "thread"},
        {"type": "turn.started"},
    ]
    invocations = [
        {
            "record_type": "start",
            "invocation": 1,
            "session_id_sha256": None,
        },
        {
            "record_type": "complete",
            "invocation": 1,
            "return_code": -15,
            "action_delta": 0,
            "before_actions": 0,
            "after_actions": 0,
            "controller_finished": True,
            "termination": "native_agent_inactivity_limit",
            "session_id_sha256": None,
        },
    ]
    trace = [{
        "type": "episode_truncated",
        "reason": "native_agent_inactivity_limit",
        "metrics": {"primitive_actions": 0},
    }]
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": "".join(
            json.dumps(row) + "\n" for row in invocations
        ).encode(),
        "game_trace.jsonl": "".join(
            json.dumps(row) + "\n" for row in trace
        ).encode(),
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "state.json": json.dumps(state).encode(),
        "agent_events.jsonl": "".join(
            json.dumps(event) + "\n" for event in events
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    result_path = attempt / "result.json"
    result_path.write_text(json.dumps(result))
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    authorization = root / f"{key}.json"
    row = {
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "absent_evidence": ["nh_http_trace.jsonl"],
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "local_pre_game_inactivity_retry": True,
        "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
    }
    authorization.write_text(json.dumps(row))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )

    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None

    (attempt / "nh_http_trace.jsonl").write_text("unexpected\n")
    row["attempt_manifest_sha256"] = _attempt_manifest_sha256(attempt)
    authorization.write_text(json.dumps(row))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_host_retry_disposition_accepts_started_read_only_stats_wait(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    result = {
        "termination": "native_agent_inactivity_limit",
        "workspace_seal": {
            "manifest_quiesced": True,
            "remaining_descendants": [],
        },
    }
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": b"invocation\n",
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": b"http\n",
        "state.json": b"state\n",
        "agent_events.jsonl": (
            json.dumps({
                "type": "item.started",
                "item": {
                    "type": "command_execution",
                    "command": "/bin/bash -lc './nh.sh stats'",
                },
            }) + "\n"
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    result_path = attempt / "result.json"
    result_path.write_text(json.dumps(result))
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    authorization = root / f"{key}.json"
    row = {
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "local_inactivity_retry": True,
        "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
    }
    authorization.write_text(json.dumps(row))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )

    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None

    events = json.loads(evidence["agent_events.jsonl"].decode())
    events["item"]["command"] = "/bin/bash -lc './nh.sh north'"
    (attempt / "agent_events.jsonl").write_text(json.dumps(events) + "\n")
    row["evidence_sha256"]["agent_events.jsonl"] = hashlib.sha256(
        (attempt / "agent_events.jsonl").read_bytes()
    ).hexdigest()
    row["attempt_manifest_sha256"] = _attempt_manifest_sha256(attempt)
    authorization.write_text(json.dumps(row))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_host_retry_disposition_accepts_attested_unfinished_local_command(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    result = {
        "termination": "native_agent_inactivity_limit",
        "workspace_seal": {
            "manifest_quiesced": True,
            "remaining_descendants": [],
        },
    }
    events = [
        {
            "type": "item.started",
            "item": {
                "id": "local-command",
                "type": "command_execution",
                "command": "/bin/bash -lc './scratch/solver'",
                "status": "in_progress",
            },
        },
        {
            "type": "item.completed",
            "item": {
                "id": "agent-message",
                "type": "agent_message",
                "text": "Waiting for the local solver.",
            },
        },
    ]
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": b"invocation\n",
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": b"http\n",
        "state.json": b"state\n",
        "agent_events.jsonl": "".join(
            json.dumps(event) + "\n" for event in events
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    result_path = attempt / "result.json"
    result_path.write_text(json.dumps(result))
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    authorization = root / f"{key}.json"
    row = {
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "local_inactivity_retry": True,
        "local_unfinished_command_retry": True,
        "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
    }
    authorization.write_text(json.dumps(row))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )

    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None

    events.insert(1, {
        "type": "item.completed",
        "item": {
            "id": "local-command",
            "type": "command_execution",
            "status": "completed",
            "exit_code": 0,
        },
    })
    (attempt / "agent_events.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    row["evidence_sha256"]["agent_events.jsonl"] = hashlib.sha256(
        (attempt / "agent_events.jsonl").read_bytes()
    ).hexdigest()
    row["attempt_manifest_sha256"] = _attempt_manifest_sha256(attempt)
    authorization.write_text(json.dumps(row))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_host_retry_disposition_accepts_stopped_local_server_loss(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    events = [
        {
            "type": "system",
            "subtype": "task_notification",
            "status": "stopped",
        },
        {
            "type": "user",
            "message": {"content": [{
                "type": "tool_result",
                "content": "Exit code 137",
                "is_error": True,
            }]},
        },
    ]
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": b"invocation\n",
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": b"http\n",
        "state.json": b"state\n",
        "agent_events.jsonl": "".join(
            json.dumps(event) + "\n" for event in events
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    (root / f"{key}.json").write_text(json.dumps({
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "local_server_loss_retry": True,
    }))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )

    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None


def test_host_retry_disposition_accepts_stopped_bounded_stats_poll(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    events = [
        {
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use",
                "name": "Bash",
                "input": {"command": (
                    "for i in $(seq 1 9); do sleep 60; ./nh.sh stats "
                    ">/tmp/s.txt 2>&1 || true; if ! grep -q -e refused -e Empty "
                    "-e Failed /tmp/s.txt; then tail -3 /tmp/s.txt; break; fi; "
                    "echo \"try $i down\"; done; true"
                )},
            }]},
        },
        {
            "type": "system",
            "subtype": "task_notification",
            "status": "stopped",
        },
        {
            "type": "user",
            "message": {"content": [{
                "type": "tool_result",
                "content": "Exit code 137\ntry 1 down\ntry 2 down\ntry 3 down",
                "is_error": True,
            }]},
        },
    ]
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": b"invocation\n",
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": b"http\n",
        "state.json": b"state\n",
        "agent_events.jsonl": "".join(
            json.dumps(event) + "\n" for event in events
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    authorization = root / f"{key}.json"
    row = {
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "local_server_loss_retry": True,
    }
    authorization.write_text(json.dumps(row))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )

    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None

    events[0]["message"]["content"][0]["input"]["command"] = (
        "for i in 1 2 3 4 5; do sleep 90; "
        "if ./nh.sh stats >/tmp/st 2>&1; then tail -3 /tmp/st; break; "
        "else echo \"fail $i: $(head -1 /tmp/st)\"; fi; done"
    )
    events[2]["message"]["content"][0]["content"] = (
        "Exit code 137\n"
        "fail 1: curl: (7) Failed to connect to 127.0.0.1 port 39577"
    )
    (attempt / "agent_events.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    row["evidence_sha256"]["agent_events.jsonl"] = hashlib.sha256(
        (attempt / "agent_events.jsonl").read_bytes()
    ).hexdigest()
    row["attempt_manifest_sha256"] = _attempt_manifest_sha256(attempt)
    authorization.write_text(json.dumps(row))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None

    events[0]["message"]["content"][0]["input"]["command"] = "./nh.sh north"
    (attempt / "agent_events.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    row["evidence_sha256"]["agent_events.jsonl"] = hashlib.sha256(
        (attempt / "agent_events.jsonl").read_bytes()
    ).hexdigest()
    row["attempt_manifest_sha256"] = _attempt_manifest_sha256(attempt)
    authorization.write_text(json.dumps(row))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_alternate_bounded_claude_server_probes_are_exact() -> None:
    poll = {
        "type": "assistant",
        "message": {"content": [{
            "type": "tool_use",
            "name": "Bash",
            "input": {"command": (
                "for i in 1 2 3 4; do sleep 60; "
                "if ./nh.sh stats >/tmp/s.txt 2>&1; "
                "then cat /tmp/s.txt | tail -5; break; "
                "else echo \"down $i\"; fi; done"
            )},
        }]},
    }
    events = [
        poll,
        {"type": "system", "subtype": "task_notification", "status": "stopped"},
        {"type": "user", "message": {"content": [{
            "type": "tool_result", "content": "Exit code 137\ndown 1",
            "is_error": True,
        }]}},
    ]
    assert _is_bounded_claude_stats_poll(poll)
    assert _is_stopped_server_loss_result(
        events, events[-1]["message"]["content"][0],
    )

    final_probe = {
        "type": "assistant",
        "message": {"content": [{
            "type": "tool_use",
            "name": "Bash",
            "input": {
                "command": "sleep 300; ./nh.sh stats 2>&1 | head -2",
            },
        }]},
    }
    assert _is_bounded_claude_stats_poll(final_probe)
    final_probe["message"]["content"][0]["input"]["command"] = (
        "sleep 300; ./nh.sh north"
    )
    assert not _is_bounded_claude_stats_poll(final_probe)

    completed = [
        {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "name": "Bash",
            "input": {"command": "sleep 280; ./nh.sh look 2>&1 | head -3"},
        }]}},
        {"type": "user", "message": {"content": [{
            "type": "tool_result", "is_error": False,
            "content": (
                "curl: (7) Failed to connect to 127.0.0.1 port 42037: "
                "Connection refused\nTraceback (most recent call last):\n"
                "  File \"<string>\", line 3, in <module>"
            ),
        }]}},
    ]
    assert _is_completed_claude_server_probe(completed)
    completed[0]["message"]["content"][0]["input"]["command"] = "./nh.sh north"
    assert not _is_completed_claude_server_probe(completed)


def test_host_retry_disposition_accepts_clean_codex_local_server_loss(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    events = [
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "/bin/bash -lc './nh.sh stats'",
                "aggregated_output": (
                    "curl: (7) Failed to connect to 127.0.0.1 port 1234"
                ),
                "exit_code": 1,
                "status": "failed",
            },
        },
        {"type": "turn.completed", "usage": {}},
    ]
    state = {
        "phase": "running",
        "outcome": None,
        "metrics": {"died": False, "ascended": False, "escaped": False},
    }
    http = {
        "method": "GET", "path": "/stats", "status": 200,
        "response": {"stats": {"game_over": False}},
    }
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": b"invocation\n",
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": (json.dumps(http) + "\n").encode(),
        "state.json": json.dumps(state).encode(),
        "agent_events.jsonl": "".join(
            json.dumps(event) + "\n" for event in events
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    authorization = root / f"{key}.json"
    row = {
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "local_server_loss_clean_exit_retry": True,
    }
    authorization.write_text(json.dumps(row))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None

    events[0]["item"]["command"] = "/bin/bash -lc './nh.sh north'"
    (attempt / "agent_events.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    row["evidence_sha256"]["agent_events.jsonl"] = hashlib.sha256(
        (attempt / "agent_events.jsonl").read_bytes()
    ).hexdigest()
    row["attempt_manifest_sha256"] = _attempt_manifest_sha256(attempt)
    authorization.write_text(json.dumps(row))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_host_retry_disposition_accepts_root_attested_nle_segfault(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    unit = "test-nethack-attempt.service"
    files = {
        "agent_events.jsonl": json.dumps({"type": "assistant"}) + "\n",
        "agent_invocations.jsonl": "",
        "dispatch.json": json.dumps({"unit": unit}),
        "game_trace.jsonl": "",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}),
        "nh_http_trace.jsonl": json.dumps({
            "status": 200,
            "response": {"stats": {
                "game_over": False, "steps": 237, "max_score": 120,
                "max_dungeon_level": 3,
            }},
        }) + "\n",
        "state.json": json.dumps({
            "phase": "running", "outcome": None,
            "metrics": {
                "primitive_actions": 237, "max_score": 120, "max_depth": 3,
                "died": False, "ascended": False, "escaped": False,
            },
        }),
    }
    for name, value in files.items():
        (attempt / name).write_text(value)
    authorization_root = tmp_path / "authorizations"
    authorization_root.mkdir()
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT",
        authorization_root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda _path: True,
    )
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    authorization = authorization_root / f"{key}.json"
    row = {
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt), "retry_safe": True,
        "seed_policy": "same_seed", "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "local_nle_segfault_retry": True, "processes_quiescent": True,
        "systemd_failure": {
            "unit": unit, "result": "core-dump",
            "exec_main_code": 3, "exec_main_status": 11,
        },
        "evidence_sha256": {
            name: hashlib.sha256((attempt / name).read_bytes()).hexdigest()
            for name in files
        },
    }
    row["attempt_manifest_sha256"] = _attempt_manifest_sha256(attempt)
    authorization.write_text(json.dumps(row))

    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None
    row["systemd_failure"]["exec_main_status"] = 9
    authorization.write_text(json.dumps(row))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_host_retry_disposition_accepts_clean_codex_server_loss_after_step(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    events = [
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "/bin/bash -lc './nh.sh stats'",
                "aggregated_output": (
                    "json.decoder.JSONDecodeError: Expecting value: "
                    "line 1 column 1 (char 0)"
                ),
                "exit_code": 1,
                "status": "failed",
            },
        },
        {"type": "turn.completed", "usage": {}},
    ]
    state = {
        "phase": "running",
        "outcome": None,
        "metrics": {
            "died": False,
            "ascended": False,
            "escaped": False,
            "final_score": 161,
            "max_score": 161,
            "primitive_actions": 733,
            "max_depth": 3,
        },
    }
    http = {
        "method": "POST", "path": "/step", "status": 200,
        "response": {"stats": {
            "game_over": False,
            "score": 161,
            "max_score": 161,
            "steps": 733,
            "max_dungeon_level": 3,
        }},
    }
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": b"invocation\n",
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": (json.dumps(http) + "\n").encode(),
        "state.json": json.dumps(state).encode(),
        "agent_events.jsonl": "".join(
            json.dumps(event) + "\n" for event in events
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    authorization = root / f"{key}.json"
    row = {
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "local_server_loss_clean_exit_retry": True,
    }
    authorization.write_text(json.dumps(row))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None

    state["metrics"]["primitive_actions"] = 734
    (attempt / "state.json").write_text(json.dumps(state))
    row["evidence_sha256"]["state.json"] = hashlib.sha256(
        (attempt / "state.json").read_bytes()
    ).hexdigest()
    row["attempt_manifest_sha256"] = _attempt_manifest_sha256(attempt)
    authorization.write_text(json.dumps(row))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_host_retry_disposition_accepts_sealed_local_thread_store_lock(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    database = attempt / "runtime/codex_home/thread_history_1.sqlite"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"sqlite")
    result = {
        "termination": "native_agent_process_failure",
        "workspace_seal": {
            "manifest_quiesced": True,
            "remaining_descendants": [],
        },
    }
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": (
            json.dumps({
                "record_type": "complete", "return_code": 1,
                "action_delta": 0,
            }) + "\n"
        ).encode(),
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": b"http\n",
        "state.json": b"state\n",
        "agent_events.jsonl": (
            json.dumps({"type": "turn.completed", "usage": {}}) + "\n"
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    (attempt / "agent_stderr.log").write_text(
        "thread-store internal error: failed to open thread history database: "
        f"failed to open thread history DB at {database}: error returned from "
        "database: (code: 5) database is locked (code -32603)\n",
        encoding="utf-8",
    )
    result_path = attempt / "result.json"
    result_path.write_text(json.dumps(result), encoding="utf-8")
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    (root / f"{key}.json").write_text(json.dumps({
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "local_thread_store_lock_retry": True,
        "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
    }))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )

    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None

    (attempt / "agent_stderr.log").write_text("provider failure\n")
    authorization = root / f"{key}.json"
    row = json.loads(authorization.read_text())
    row["attempt_manifest_sha256"] = _attempt_manifest_sha256(attempt)
    authorization.write_text(json.dumps(row))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_host_retry_disposition_accepts_local_agent_scope_launch_failure(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    result = {
        "termination": "native_agent_process_failure",
        "workspace_seal": {
            "manifest_quiesced": True,
            "remaining_descendants": [],
        },
    }
    events = [
        {"type": "thread.started", "thread_id": "prior"},
        {"type": "turn.completed", "usage": {}},
    ]
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": (
            json.dumps({
                "record_type": "complete", "invocation": 2,
                "return_code": 1, "action_delta": 0,
            }) + "\n"
        ).encode(),
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": b"http\n",
        "state.json": b"state\n",
        "agent_events.jsonl": "".join(
            json.dumps(event) + "\n" for event in events
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    (attempt / "agent_stderr.log").write_text(
        "Failed to start transient scope unit: Transport endpoint is not connected\n",
        encoding="utf-8",
    )
    result_path = attempt / "result.json"
    result_path.write_text(json.dumps(result), encoding="utf-8")
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    authorization = root / f"{key}.json"
    row = {
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "local_agent_scope_launch_retry": True,
        "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
    }
    authorization.write_text(json.dumps(row))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )

    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None

    events.append({"type": "thread.started", "thread_id": "final"})
    (attempt / "agent_events.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events),
        encoding="utf-8",
    )
    row["evidence_sha256"]["agent_events.jsonl"] = hashlib.sha256(
        (attempt / "agent_events.jsonl").read_bytes()
    ).hexdigest()
    row["attempt_manifest_sha256"] = _attempt_manifest_sha256(attempt)
    authorization.write_text(json.dumps(row))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_host_retry_disposition_accepts_claude_rate_limit_then_scope_failure(
    tmp_path: Path, monkeypatch,
) -> None:
    attempt = tmp_path / "attempt_001"
    attempt.mkdir()
    result = {
        "termination": "native_agent_process_failure",
        "workspace_seal": {
            "manifest_quiesced": True,
            "remaining_descendants": [],
        },
    }
    events = [{
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "result": (
            "API Error: Request rejected (429) \u00b7 rate limit exceeded for "
            "test-principal"
        ),
        "usage": {"output_tokens": 17},
    }]
    invocations = [
        {"record_type": "start", "invocation": 1},
        {
            "record_type": "complete", "invocation": 1,
            "return_code": 1, "action_delta": 60,
        },
        {"record_type": "start", "invocation": 2},
        {
            "record_type": "complete", "invocation": 2,
            "return_code": 1, "action_delta": 0,
        },
    ]
    evidence = {
        "dispatch.json": b"dispatch\n",
        "agent_invocations.jsonl": "".join(
            json.dumps(invocation) + "\n" for invocation in invocations
        ).encode(),
        "game_trace.jsonl": b"game\n",
        "launch_manifest.json": json.dumps({"seed_sha256": "s" * 64}).encode(),
        "nh_http_trace.jsonl": b"http\n",
        "state.json": b"state\n",
        "agent_events.jsonl": "".join(
            json.dumps(event) + "\n" for event in events
        ).encode(),
    }
    for relative, contents in evidence.items():
        (attempt / relative).write_bytes(contents)
    (attempt / "agent_stderr.log").write_text(
        "Failed to start transient scope unit: Transport endpoint is not connected\n",
        encoding="utf-8",
    )
    result_path = attempt / "result.json"
    result_path.write_text(json.dumps(result), encoding="utf-8")
    root = tmp_path / "authorizations"
    root.mkdir()
    key = hashlib.sha256(str(attempt.resolve()).encode()).hexdigest()
    authorization = root / f"{key}.json"
    row = {
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": str(attempt.resolve()),
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {
            relative: hashlib.sha256(contents).hexdigest()
            for relative, contents in evidence.items()
        },
        "attempt_manifest_sha256": _attempt_manifest_sha256(attempt),
        "claude_rate_limit_then_scope_launch_retry": True,
        "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
    }
    authorization.write_text(json.dumps(row))
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.HOST_RETRY_DISPOSITION_ROOT", root,
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts._trusted_host_file", lambda path: True,
    )

    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is not None

    events[0]["result"] = "API Error: unrelated failure"
    (attempt / "agent_events.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events),
        encoding="utf-8",
    )
    row["evidence_sha256"]["agent_events.jsonl"] = hashlib.sha256(
        (attempt / "agent_events.jsonl").read_bytes()
    ).hexdigest()
    row["attempt_manifest_sha256"] = _attempt_manifest_sha256(attempt)
    authorization.write_text(json.dumps(row))
    assert load_host_retry_disposition(
        attempt, expected_seed_sha256="s" * 64,
    ) is None


def test_retry_reservation_embeds_one_successor_binding(
    tmp_path: Path, monkeypatch,
) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    (campaign / "campaign.json").write_text(json.dumps({
        "unit_prefix": "test", "models": {"sol": ["codex", "model"]},
    }))
    first = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
        batch="first",
    )
    authorization = {
        "schema_version": "nethack-v4-host-retry-disposition.v1",
        "attempt": first["output"],
        "retry_safe": True,
        "seed_policy": "same_seed",
        "seed_sha256": "s" * 64,
        "authorized_successor_attempt_id": "attempt_002",
        "evidence_sha256": {name: "e" * 64 for name in (
            "agent_events.jsonl", "agent_invocations.jsonl", "dispatch.json",
            "game_trace.jsonl", "launch_manifest.json", "nh_http_trace.jsonl",
            "state.json",
        )},
        "attempt_manifest_sha256": "m" * 64,
        "authorization_path": "/root/retry.json",
        "authorization_sha256": "a" * 64,
    }
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_attempts.load_host_retry_disposition",
        lambda path, **kwargs: authorization if path == Path(first["output"]) else None,
    )
    second = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
        batch="second",
        retry_disposition_path=Path("/root/retry.json"),
        retry_disposition_sha256="a" * 64,
        retry_of_attempt="attempt_001",
        retry_seed_sha256="s" * 64,
    )
    dispatch = json.loads((Path(second["output"]) / "dispatch.json").read_text())
    assert second["attempt_id"] == "attempt_002"
    assert dispatch["host_retry_disposition"] == authorization


def test_consumed_host_disposition_cannot_authorize_another_retry(
    tmp_path: Path, monkeypatch,
) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    (campaign / "campaign.json").write_text(json.dumps({
        "unit_prefix": "test", "models": {"sol": ["codex", "model"]},
        "max_infrastructure_attempts": 6,
    }))
    first = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
        batch="first",
    )
    second = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
        batch="second",
    )
    first_dispatch = Path(first["output"]) / "dispatch.json"
    first_row = json.loads(first_dispatch.read_text())
    first_row["reserved_epoch_seconds"] = 1
    first_dispatch.write_text(json.dumps(first_row))
    (Path(first["output"]) / "agent_events.jsonl").write_text("completed\n")
    (Path(second["output"]) / "result.json").write_text("{}")

    class Inactive:
        returncode = 3

    monkeypatch.setattr(
        "nethack_llm.nethack_v4_campaign.subprocess.run", lambda *a, **k: Inactive(),
    )
    monkeypatch.setattr(
        "nethack_llm.nethack_v4_campaign.load_host_retry_disposition",
        lambda path, **kwargs: {
            "authorization_path": "/root/disposition.json",
            "authorization_sha256": "a" * 64,
            "authorized_successor_attempt_id": "attempt_002",
        } if path == Path(first["output"]) else None,
    )

    def fake_verify(**kwargs):
        receipt = {
            "eligible": False,
            "retryable": False,
            "classification": "post_start_failure_no_replay",
            "errors": ["failed"],
        }
        path = Path(kwargs["receipt_path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(receipt))
        return receipt

    monkeypatch.setattr(
        "nethack_llm.nethack_v4_campaign.verify_game_attempt", fake_verify,
    )
    paths, statuses, launches = _resolve_attempts(
        campaign=campaign, model_tag="sol", checkpoint=0,
    )
    assert paths is None
    assert 0 not in launches
    assert statuses["train_0"]["state"] == "terminal_ineligible"
