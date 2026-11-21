"""Independent host-side verification for NetHack v4 game attempts."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any

from .nethack_v3_protocol import inventory_manifest, inventory_manifest_sha256
from .nethack_v4_attempts import (
    HOST_RETRY_DISPOSITION_SCHEMA,
    HOST_RETRY_REQUIRED_EVIDENCE,
    VERIFICATION_POLICY_VERSION,
    VERIFICATION_SCHEMA,
    expected_verifier_source_sha256,
    load_host_retry_disposition,
)


SCHEMA = VERIFICATION_SCHEMA
RESULT_SCHEMA = "nethack-yippee-native-agent.v4"
ELIGIBLE_TERMINATIONS = {
    "ascended", "escaped", "quit", "died", "environment_step_limit",
    "actor_forfeit",
}
REQUIRED_ARTIFACTS = {
    "agent_events.jsonl", "agent_invocations.jsonl", "agent_stderr.log",
    "game_trace.jsonl", "launch_manifest.json", "nh_http_trace.jsonl",
    "result.json", "solver_prompt.txt", "state.json", "transcript.json",
}
IDENTITY_FIELDS = {
    "schema_version", "model", "model_tag", "transport", "checkpoint",
    "repetition", "episode_id", "seed_sha256", "character",
    "max_primitive_actions", "game_wall_seconds", "source_commit",
    "trace_schema_version",
}
# Historical pre-seal runtimes can take several seconds to drain a final
# command pipeline after the controller records its terminal result. Exact
# root authorization still binds every changed path, hash, and timestamp.
POST_RESULT_SCRATCH_GRACE_SECONDS = 5.0
POST_RESULT_RECONCILABLE_PATHS = {
    "memory/levels.json",
    "memory/prayer_log.json",
    "scratch/nhctl_last.txt",
    "scratch/nhctl_state.json",
    "scratch/o.txt",
    "scratch/solver_state.json",
}
POST_RESULT_RECONCILABLE_TERMINATIONS = ELIGIBLE_TERMINATIONS | {
    "game_wall_time_limit",
}
HOST_RECONCILIATION_ROOT = Path("/var/lib/nethack-v4-reconciliations")


def is_checkpoint_eligible_termination(
    termination: str, *, primitive_actions: int, game_wall_seconds: int,
) -> bool:
    """Return whether a completed attempt should contribute its observed score."""

    if termination in ELIGIBLE_TERMINATIONS:
        return True
    # Yippee scores the current environment state when its agent reply returns,
    # even if NetHack itself is still active. Match that endpoint semantics: a
    # voluntary agent exit is a poor but valid rollout, not missing
    # infrastructure evidence. This includes a repeated refusal to start;
    # selectively replaying that zero-score behavior would bias evaluation.
    if termination == "native_agent_repeated_clean_exit":
        return True
    if termination == "game_wall_time_limit" and game_wall_seconds > 0:
        return True
    return False


def _repeated_clean_exit_evidence_errors(
    *, result: dict[str, Any], trace: list[dict[str, Any]],
    events: list[dict[str, Any]], invocations: list[dict[str, Any]],
) -> list[str]:
    """Independently prove the runner's eight-clean-exit terminal condition."""

    failures: list[str] = []
    expected = int(result.get("agent_invocations") or 0)
    starts = [
        row for row in invocations
        if row.get("record_type") in {None, "start"}
    ]
    completions = [row for row in invocations if row.get("record_type") == "complete"]
    if expected < 8 or len(starts) != expected:
        failures.append("clean exit invocation count is not independently complete")
    if any(
        row.get("invocation") != index
        or not isinstance(row.get("epoch_seconds"), (int, float))
        for index, row in enumerate(starts, start=1)
    ):
        failures.append("clean exit invocation starts are malformed or non-contiguous")
    markers = [
        row for row in trace
        if row.get("type") == "episode_truncated"
        and row.get("reason") == "native_agent_repeated_clean_exit"
    ]
    if len(markers) != 1:
        failures.append("clean exit lacks exactly one matching terminal trace marker")

    transport = str(result.get("transport") or "")
    if transport == "codex":
        successful = sum(row.get("type") == "turn.completed" for row in events)
        failed = any(row.get("type") == "turn.failed" for row in events)
    elif transport == "claude":
        successful = sum(
            row.get("type") == "result"
            and row.get("subtype") == "success"
            and row.get("is_error") is not True
            for row in events
        )
        failed = any(
            row.get("type") == "result"
            and (
                row.get("is_error") is True
                or row.get("subtype") not in {None, "success"}
            )
            for row in events
        )
    else:
        successful, failed = 0, True
    if completions:
        if successful < 8:
            failures.append("clean exit lacks eight successful native-agent event returns")
        by_invocation = {
            row.get("invocation"): row for row in completions
            if isinstance(row.get("invocation"), int)
        }
        if len(completions) != expected or len(by_invocation) != expected:
            failures.append("clean exit invocation completions are incomplete")
        previous_after: int | None = None
        for index, start in enumerate(starts, start=1):
            completion = by_invocation.get(index)
            started_at = start.get("epoch_seconds")
            completed_at = completion.get("epoch_seconds") if completion else None
            next_started_at = (
                starts[index].get("epoch_seconds") if index < len(starts) else None
            )
            if (
                not isinstance(started_at, (int, float))
                or not isinstance(completed_at, (int, float))
                or completed_at < started_at
                or (
                    isinstance(next_started_at, (int, float))
                    and completed_at > next_started_at
                )
            ):
                failures.append("clean exit invocation completion ordering is invalid")
                break
            before = completion.get("before_actions")
            after = completion.get("after_actions")
            delta = completion.get("action_delta")
            if (
                not isinstance(before, int) or isinstance(before, bool)
                or not isinstance(after, int) or isinstance(after, bool)
                or not isinstance(delta, int) or isinstance(delta, bool)
                or before < 0 or after < before or delta != after - before
                or (previous_after is not None and before != previous_after)
            ):
                failures.append("clean exit invocation action accounting is inconsistent")
                break
            previous_after = after
        for invocation in range(max(1, expected - 7), expected + 1):
            row = by_invocation.get(invocation)
            if not isinstance(row, dict) or row.get("return_code") != 0:
                failures.append("clean exit tail contains an unsuccessful invocation")
                break
            if row.get("action_delta") != 0:
                failures.append("clean exit tail contains NetHack progress")
                break
            if row.get("controller_finished") is not False or row.get("termination") not in {None, ""}:
                failures.append("clean exit tail contains a controller terminal state")
                break
        final = by_invocation.get(expected)
        if not isinstance(final, dict) or result.get("return_code") != final.get("return_code"):
            failures.append("clean exit final return code does not match invocation evidence")
        metrics = result.get("metrics")
        final_actions = final.get("after_actions") if isinstance(final, dict) else None
        if (
            not isinstance(metrics, dict)
            or final_actions != metrics.get("primitive_actions")
        ):
            failures.append("clean exit final action count does not match result metrics")
    elif len(starts) == expected and expected >= 8:
        # Legacy trace-v2 attempts predate explicit completion records. Codex's
        # turn.completed (or Claude's successful result) plus the next start
        # proves each process returned. The final result return code proves the
        # last return, and timestamps prove no action occurred in the tail.
        if successful != expected or failed or result.get("return_code") != 0:
            failures.append("legacy clean exit lacks successful native-agent returns")
        primitive_times = [
            float(row["epoch_seconds"])
            for row in trace
            if row.get("type") == "primitive_action"
            and isinstance(row.get("epoch_seconds"), (int, float))
        ]
        tail_start = starts[-8].get("epoch_seconds")
        if not isinstance(tail_start, (int, float)):
            failures.append("legacy clean exit tail start is missing")
        elif primitive_times and max(primitive_times) >= float(tail_start):
            failures.append("clean exit tail contains NetHack progress")
    return failures


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} is not a JSON object")
    return value


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for index, line in enumerate(handle, 1):
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{index}: invalid JSON: {exc}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"{path}:{index}: row is not an object")
            rows.append(value)
    return rows


def _tree_manifest(root: Path) -> dict[str, str]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"unsafe or missing tree: {root}")
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        mode = path.lstat().st_mode
        relative = path.relative_to(root).as_posix()
        if stat.S_ISLNK(mode):
            raise ValueError(f"symlink in verified tree: {relative}")
        if path.is_dir():
            continue
        if not stat.S_ISREG(mode) or path.stat().st_nlink != 1:
            raise ValueError(f"unsafe file in verified tree: {relative}")
        result[relative] = _sha256(path)
    return result


def _trusted_host_authorization(path: Path) -> bool:
    try:
        resolved = path.resolve(strict=True)
        root = HOST_RECONCILIATION_ROOT.resolve(strict=True)
        resolved.relative_to(root)
        file_stat = resolved.stat()
        root_stat = root.stat()
    except (OSError, ValueError):
        return False
    return (
        resolved.parent == root
        and stat.S_ISREG(file_stat.st_mode)
        and file_stat.st_nlink == 1
        and file_stat.st_uid == 0
        and file_stat.st_mode & 0o022 == 0
        and root_stat.st_uid == 0
        and root_stat.st_mode & 0o022 == 0
    )


def _reconcile_post_result_workspace_write(
    *, attempt_root: Path, result: dict[str, Any], actual_manifest: dict[str, str],
) -> dict[str, Any] | None:
    """Validate an exact host authorization for a historical sealing race."""

    recorded = result.get("final_workspace_manifest")
    if not isinstance(recorded, dict):
        return None
    changed = sorted(
        path for path in set(recorded) | set(actual_manifest)
        if recorded.get(path) != actual_manifest.get(path)
    )
    if not changed or set(changed) - POST_RESULT_RECONCILABLE_PATHS:
        return None
    if str(result.get("termination") or "") not in POST_RESULT_RECONCILABLE_TERMINATIONS:
        return None

    result_path = attempt_root / "result.json"
    result_mtime_ns = result_path.stat().st_mtime_ns
    changes: list[dict[str, Any]] = []
    for relative in changed:
        path = attempt_root / "workspace" / relative
        if relative not in recorded or relative not in actual_manifest:
            return None
        if not path.is_file() or path.is_symlink():
            return None
        mtime_ns = path.stat().st_mtime_ns
        delta_ns = mtime_ns - result_mtime_ns
        if delta_ns < 0 or delta_ns > int(
            POST_RESULT_SCRATCH_GRACE_SECONDS * 1_000_000_000
        ):
            return None
        changes.append({
            "path": relative,
            "recorded_sha256": recorded[relative],
            "actual_sha256": actual_manifest[relative],
            "mtime_ns": mtime_ns,
            "result_mtime_ns": result_mtime_ns,
            "post_result_delta_ns": delta_ns,
        })
    evidence = {
        "schema_version": "nethack-yippee-post-result-scratch-reconciliation.v1",
        "attempt": str(attempt_root),
        "result_sha256": _sha256(result_path),
        "termination": result.get("termination"),
        "recorded_manifest_sha256": hashlib.sha256(
            _canonical(recorded).encode()
        ).hexdigest(),
        "actual_manifest_sha256": hashlib.sha256(
            _canonical(actual_manifest).encode()
        ).hexdigest(),
        "changes": changes,
    }
    authorization_path = HOST_RECONCILIATION_ROOT / f"{evidence['result_sha256']}.json"
    if not _trusted_host_authorization(authorization_path):
        return None
    try:
        authorization = _read_json(authorization_path)
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if any(authorization.get(key) != value for key, value in evidence.items()):
        return None
    return {
        **evidence,
        "authorization_path": str(authorization_path),
        "authorization_sha256": _sha256(authorization_path),
        "authorized_at": authorization.get("authorized_at"),
        "reason": authorization.get("reason"),
    }


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("x", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _explicit_terminal_rate_limit(events: list[dict[str, Any]]) -> bool:
    if not events:
        return False
    terminal = events[-1]
    terminal_error = terminal.get("error")
    if isinstance(terminal_error, dict):
        terminal_error = terminal_error.get("message")
    if (
        terminal.get("type") == "turn.failed"
        and isinstance(terminal_error, str)
        and "rate limit exceeded" in terminal_error.lower()
    ):
        return True
    return bool(
        terminal.get("terminal_reason") == "api_error"
        and (
            terminal.get("error") == "rate_limit"
            or terminal.get("api_error_status") == 429
            or terminal.get("error_status") == 429
        )
    )


def _allowed_runtime_commits(config: dict[str, Any]) -> set[str]:
    result = {str(config["source_commit"])}
    for value in config.get("runtime_source_commits", []):
        if isinstance(value, str):
            result.add(value)
    return result


def scheduled_seed(
    config: dict[str, Any], checkpoint: int, repetition: int,
) -> int:
    """Return the configured seed for one logical checkpoint slot."""

    schedule = config.get("seed_schedule", {})
    mode = schedule.get("mode", "checkpoint_repetition")
    if mode == "fixed":
        value = schedule.get("fixed_seed")
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError("fixed seed schedule requires a non-negative fixed_seed")
        return value
    elif mode == "checkpoint_repetition":
        base = int(schedule.get("base_seed", 0))
        return (
            base
            + checkpoint * int(config.get("games_per_checkpoint", 10))
            + repetition
        )
    raise ValueError(f"unsupported seed schedule mode: {mode}")


def _expected_seed_and_replacement(
    config: dict[str, Any], model_tag: str, checkpoint: int, repetition: int,
) -> tuple[int, dict[str, Any] | None]:
    seed = scheduled_seed(config, checkpoint, repetition)
    key = f"{model_tag}/{checkpoint}/{repetition}"
    replacements = config.get("replacement_seeds", {})
    if not isinstance(replacements, dict):
        raise ValueError("replacement_seeds must be an object")
    replacement = replacements.get(key)
    if replacement is None:
        return seed, None
    if not isinstance(replacement, dict):
        raise ValueError("replacement seed entry must be an object")
    value = replacement.get("seed")
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("replacement seed must be a non-negative integer")
    policy = config.get("replacement_seed_policy") or {}
    grandfathered = policy.get("grandfathered_different_seed_slots") or []
    if (
        policy.get("mode") == "same_seed"
        and key not in grandfathered
        and value != seed
    ):
        raise ValueError("replacement seed must equal the scheduled seed")
    return value, replacement


def verify_game_attempt(
    *,
    campaign: Path | str,
    model_tag: str,
    checkpoint: int,
    repetition: int,
    attempt: Path | str,
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Derive eligibility from immutable host evidence, never producer claims."""

    campaign_root = Path(campaign).resolve()
    attempt_root = Path(attempt).resolve()
    errors: list[str] = []
    checks: dict[str, Any] = {}

    def require(condition: bool, message: str) -> None:
        if not condition:
            errors.append(message)

    try:
        config = _read_json(campaign_root / "campaign.json")
    except Exception as exc:
        config = {}
        errors.append(f"campaign config: {type(exc).__name__}: {exc}")

    expected_model: list[str] | None = None
    if config:
        value = config.get("models", {}).get(model_tag)
        if isinstance(value, list) and len(value) == 2:
            expected_model = [str(value[0]), str(value[1])]
        else:
            errors.append(f"model tag is absent from campaign: {model_tag}")

    documents: dict[str, dict[str, Any]] = {}
    for name in ("launch_manifest.json", "result.json", "artifact_manifest.json"):
        try:
            documents[name] = _read_json(attempt_root / name)
        except Exception as exc:
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
    launch = documents.get("launch_manifest.json", {})
    result = documents.get("result.json", {})
    artifacts = documents.get("artifact_manifest.json", {})
    termination = str(result.get("termination") or "")

    try:
        expected_seed, replacement = _expected_seed_and_replacement(
            config, model_tag, checkpoint, repetition,
        )
    except Exception as exc:
        expected_seed, replacement = 0, None
        errors.append(f"seed configuration: {type(exc).__name__}: {exc}")
    expected_seed_sha = hashlib.sha256(
        _canonical([expected_seed, expected_seed]).encode()
    ).hexdigest()
    expected_episode = f"checkpoint_{checkpoint:03d}_train_valkyrie_r{repetition}"
    expected_slot = (
        campaign_root / model_tag / "epochs" / f"epoch_{checkpoint:03d}"
        / "games" / f"train_{repetition}"
    ).resolve()
    expected_attempts = expected_slot / "attempts"
    if replacement is not None:
        supersedes = replacement.get("supersedes_attempt")
        disposition = replacement.get("disposition_path")
        disposition_sha256 = replacement.get("disposition_sha256")
        require(
            isinstance(supersedes, str)
            and supersedes.startswith("attempt_")
            and (expected_attempts / supersedes).is_dir(),
            "replacement seed does not name an existing superseded attempt",
        )
        try:
            disposition_path = Path(str(disposition)).resolve()
            disposition_path.relative_to(campaign_root)
            require(disposition_path.is_file(), "replacement disposition is absent")
            require(
                isinstance(disposition_sha256, str)
                and len(disposition_sha256) == 64
                and _sha256(disposition_path) == disposition_sha256,
                "replacement disposition hash mismatch",
            )
        except Exception as exc:
            errors.append(f"replacement disposition: {type(exc).__name__}: {exc}")
        checks["replacement_seed"] = {
            "seed": expected_seed,
            "supersedes_attempt": supersedes,
            "disposition_path": str(disposition),
            "disposition_sha256": disposition_sha256,
        }
    require(
        attempt_root == expected_slot
        or (
            attempt_root.parent == expected_attempts
            and attempt_root.name.startswith("attempt_")
        ),
        "attempt path is outside its logical game slot",
    )
    expected_identity = {
        "model_tag": model_tag,
        "checkpoint": checkpoint,
        "repetition": repetition,
        "episode_id": expected_episode,
        "seed_sha256": expected_seed_sha,
        "character": config.get("character"),
        "max_primitive_actions": config.get("max_primitive_actions"),
        "game_wall_seconds": config.get("game_wall_seconds"),
    }
    if expected_model:
        expected_identity.update({"transport": expected_model[0], "model": expected_model[1]})
    for field, expected in expected_identity.items():
        require(launch.get(field) == expected, f"launch {field} mismatch")
        require(result.get(field) == expected, f"result {field} mismatch")
    for field in IDENTITY_FIELDS:
        if field in launch or field in result:
            require(launch.get(field) == result.get(field), f"launch/result {field} mismatch")
    require(result.get("schema_version") == RESULT_SCHEMA, "unexpected result schema")
    require(
        launch.get("source_commit") in _allowed_runtime_commits(config),
        "runtime source commit is not authorized by campaign",
    )
    environment = launch.get("environment")
    require(
        isinstance(environment, dict)
        and environment.get("gym_id") == "NetHackChallenge-v0",
        "environment is not NetHackChallenge-v0",
    )
    dispatch_path = attempt_root / "dispatch.json"
    if int(config.get("attempt_layout_version", 0)) >= 1:
        try:
            dispatch = _read_json(dispatch_path)
            require(
                Path(str(dispatch.get("campaign"))).resolve() == campaign_root,
                "dispatch campaign mismatch",
            )
            for field, expected in {
                "model_tag": model_tag,
                "checkpoint": checkpoint,
                "repetition": repetition,
                "attempt_id": attempt_root.name,
            }.items():
                require(dispatch.get(field) == expected, f"dispatch {field} mismatch")
            require(
                launch.get("dispatch_sha256") == _sha256(dispatch_path),
                "launch dispatch binding mismatch",
            )
            require(
                launch.get("attempt_id") == dispatch.get("attempt_id"),
                "launch attempt identity mismatch",
            )
            retry_disposition = dispatch.get("host_retry_disposition")
            if retry_disposition is not None:
                require(
                    isinstance(retry_disposition, dict),
                    "dispatch retry disposition is invalid",
                )
                if isinstance(retry_disposition, dict):
                    prior = Path(str(retry_disposition.get("attempt"))).resolve()
                    require(
                        prior.parent == expected_attempts
                        and prior.name.startswith("attempt_")
                        and prior != attempt_root,
                        "dispatch retry disposition prior attempt mismatch",
                    )
                    require(
                        retry_disposition.get("schema_version")
                        == HOST_RETRY_DISPOSITION_SCHEMA,
                        "dispatch retry disposition schema mismatch",
                    )
                    require(
                        retry_disposition.get("authorized_successor_attempt_id")
                        == attempt_root.name,
                        "dispatch retry disposition successor mismatch",
                    )
                    require(
                        retry_disposition.get("seed_sha256") == expected_seed_sha,
                        "dispatch retry disposition seed mismatch",
                    )
                    require(
                        retry_disposition.get("retry_safe") is True
                        and retry_disposition.get("seed_policy") == "same_seed",
                        "dispatch retry disposition is not retry-safe",
                    )
                    expected_retry_evidence = HOST_RETRY_REQUIRED_EVIDENCE
                    if retry_disposition.get("local_pre_game_inactivity_retry") is True:
                        expected_retry_evidence = expected_retry_evidence - {
                            "nh_http_trace.jsonl"
                        }
                    require(
                        set(retry_disposition.get("evidence_sha256") or {})
                        == expected_retry_evidence,
                        "dispatch retry disposition evidence coverage mismatch",
                    )
                    require(
                        isinstance(
                            retry_disposition.get("attempt_manifest_sha256"), str,
                        )
                        and len(retry_disposition["attempt_manifest_sha256"]) == 64,
                        "dispatch retry disposition attempt hash is absent",
                    )
                    require(
                        isinstance(retry_disposition.get("authorization_sha256"), str)
                        and len(retry_disposition["authorization_sha256"]) == 64,
                        "dispatch retry authorization hash is absent",
                    )
                    trusted_retry = load_host_retry_disposition(
                        prior, expected_seed_sha256=expected_seed_sha,
                    )
                    require(
                        trusted_retry == retry_disposition,
                        "dispatch retry disposition does not match root authorization",
                    )
                    checks["host_retry_disposition"] = retry_disposition
        except Exception as exc:
            errors.append(f"dispatch: {type(exc).__name__}: {exc}")

    inventory = (
        campaign_root / model_tag / "checkpoints"
        / f"checkpoint_{checkpoint:03d}" / "inventory"
    )
    try:
        inventory_digest = inventory_manifest_sha256(inventory_manifest(inventory))
        binding = launch.get("native_workspace_binding", {})
        require(
            isinstance(binding, dict)
            and binding.get("source_inventory_manifest_sha256") == inventory_digest,
            "source inventory binding mismatch",
        )
        checks["source_inventory_manifest_sha256"] = inventory_digest
    except Exception as exc:
        errors.append(f"source inventory: {type(exc).__name__}: {exc}")

    if artifacts:
        require(REQUIRED_ARTIFACTS.issubset(artifacts), "required artifact is absent")
        actual_top_level = {
            path.name for path in attempt_root.iterdir()
            if path.is_file() and path.name != "artifact_manifest.json"
        }
        require(set(artifacts) == actual_top_level, "artifact manifest coverage mismatch")
        for name, digest in artifacts.items():
            path = attempt_root / name
            if not path.is_file() or path.is_symlink():
                errors.append(f"artifact is missing or unsafe: {name}")
            elif _sha256(path) != digest:
                errors.append(f"artifact hash mismatch: {name}")
        checks["artifact_manifest_sha256"] = _sha256(
            attempt_root / "artifact_manifest.json"
        )

    try:
        workspace_manifest = _tree_manifest(attempt_root / "workspace")
        recorded_workspace_manifest = result.get("final_workspace_manifest")
        reconciliation = None
        if workspace_manifest != recorded_workspace_manifest:
            reconciliation = _reconcile_post_result_workspace_write(
                attempt_root=attempt_root, result=result,
                actual_manifest=workspace_manifest,
            )
            require(reconciliation is not None, "final workspace manifest mismatch")
        if reconciliation is not None:
            checks["post_result_workspace_reconciliation"] = reconciliation
        if isinstance(recorded_workspace_manifest, dict):
            checks["recorded_final_workspace_manifest_sha256"] = hashlib.sha256(
                _canonical(recorded_workspace_manifest).encode()
            ).hexdigest()
        checks["final_workspace_manifest_sha256"] = hashlib.sha256(
            _canonical(workspace_manifest).encode()
        ).hexdigest()
        workspace_seal = result.get("workspace_seal")
        if workspace_seal is not None:
            require(
                isinstance(workspace_seal, dict)
                and workspace_seal.get("manifest_quiesced") is True
                and (
                    not workspace_seal.get("service_managed")
                    or (
                        workspace_seal.get("cgroup_available") is True
                        and workspace_seal.get("remaining_descendants") == []
                    )
                ),
                "workspace did not seal cleanly",
            )
            checks["workspace_seal"] = workspace_seal
    except Exception as exc:
        errors.append(f"workspace: {type(exc).__name__}: {exc}")

    trace: list[dict[str, Any]] = []
    http_trace: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    invocations: list[dict[str, Any]] = []
    try:
        trace = _read_jsonl(attempt_root / "game_trace.jsonl")
        http_trace = _read_jsonl(attempt_root / "nh_http_trace.jsonl")
        events = _read_jsonl(attempt_root / "agent_events.jsonl")
        invocations = _read_jsonl(attempt_root / "agent_invocations.jsonl")
    except Exception as exc:
        errors.append(f"trace: {type(exc).__name__}: {exc}")
    starts = [row for row in trace if row.get("type") == "episode_start"]
    prestart_refusal = (
        termination == "native_agent_repeated_clean_exit"
        and int((result.get("metrics") or {}).get("primitive_actions") or 0) == 0
        and not starts
    )
    require(
        len(starts) == (0 if prestart_refusal else 1),
        "trace episode_start count does not match terminal state",
    )
    if starts:
        require(starts[0].get("seed_pair") == [expected_seed, expected_seed], "trace seed mismatch")
        require(starts[0].get("character") == config.get("character"), "trace character mismatch")
    primitives = [row for row in trace if row.get("type") == "primitive_action"]
    require(
        [row.get("index") for row in primitives] == list(range(1, len(primitives) + 1)),
        "primitive action indices are not contiguous",
    )
    metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
    require(
        int(metrics.get("primitive_actions") or 0)
        <= int(config.get("max_primitive_actions", 0)),
        "primitive action ceiling exceeded",
    )
    require(metrics.get("primitive_actions") == len(primitives), "primitive action count mismatch")
    if int(launch.get("trace_schema_version") or 1) >= 2:
        if prestart_refusal:
            require(
                not starts,
                "trace-v2 prestart refusal unexpectedly contains an episode start",
            )
        else:
            require(
                len(starts) == 1
                and isinstance(starts[0].get("epoch_seconds"), (int, float))
                and isinstance(starts[0].get("public_observation_sha256"), str)
                and len(starts[0]["public_observation_sha256"]) == 64,
                "trace-v2 episode start lacks timestamp or public-observation hash",
            )
        manual = [row for row in primitives if not row.get("automatic")]
        require(
            [row.get("decision_id") for row in manual]
            == list(range(1, len(manual) + 1)),
            "trace-v2 decision IDs are not contiguous",
        )
        successful_steps = {
            int(row["index"]): row
            for row in http_trace
            if row.get("method") == "POST" and row.get("path") == "/step"
            and row.get("status") == 200 and isinstance(row.get("index"), int)
        }
        for row in primitives:
            request_id = row.get("request_id")
            require(
                isinstance(row.get("epoch_seconds"), (int, float)),
                f"trace-v2 action {row.get('index')} lacks timestamp",
            )
            require(
                isinstance(row.get("decision_id"), int)
                and int(row["decision_id"]) > 0,
                f"trace-v2 action {row.get('index')} lacks decision ID",
            )
            require(
                isinstance(request_id, int) and request_id in successful_steps,
                f"trace-v2 action {row.get('index')} lacks HTTP request binding",
            )
            digest = row.get("public_observation_sha256")
            require(
                isinstance(digest, str) and len(digest) == 64,
                f"trace-v2 action {row.get('index')} lacks observation hash",
            )
        for row in manual:
            request = successful_steps.get(int(row.get("request_id") or -1), {})
            require(
                request.get("body", {}).get("action") == row.get("action"),
                f"trace-v2 action {row.get('index')} request mismatch",
            )
    if primitives:
        observed_max_score = max(int(row.get("status", {}).get("score", 0)) for row in primitives)
        observed_max_depth = max(int(row.get("status", {}).get("depth", 0)) for row in primitives)
        require(metrics.get("max_score") == observed_max_score, "max score does not match trace")
        require(metrics.get("max_depth") == observed_max_depth, "max depth does not match trace")
    resets = [
        row for row in http_trace
        if row.get("method") == "POST" and row.get("path") == "/reset"
        and row.get("status") == 200
    ]
    require(
        len(resets) == (0 if prestart_refusal else 1),
        "successful reset count does not match terminal state",
    )

    try:
        state = _read_json(attempt_root / "state.json")
        transcript = _read_json(attempt_root / "transcript.json")
        require(state.get("phase") == "finished", "state is not terminal")
        require(state.get("metrics") == metrics, "state metrics mismatch")
        require(transcript.get("metrics") == metrics, "transcript metrics mismatch")
        require(state.get("termination") == result.get("termination"), "state termination mismatch")
        require(transcript.get("termination") == result.get("termination"), "transcript termination mismatch")
    except Exception as exc:
        errors.append(f"terminal records: {type(exc).__name__}: {exc}")

    infrastructure_wait = 0.0
    recoveries_path = attempt_root / "agent_recoveries.jsonl"
    if recoveries_path.is_file():
        try:
            recoveries = _read_jsonl(recoveries_path)
            starts_count = sum(
                row.get("type") == "explicit_rate_limit_backoff" for row in recoveries
            )
            finished_waits = [
                row for row in recoveries
                if row.get("type") in {
                    "explicit_rate_limit_wait_finished",
                    "claude_admission_wait_finished",
                    "provider_retry_wait_finished",
                }
            ]
            admission_count = sum(
                row.get("type") == "claude_admission_wait_finished"
                for row in recoveries
            )
            provider_count = sum(
                row.get("type") == "provider_retry_wait_finished"
                for row in recoveries
            )
            infrastructure_wait = sum(
                float(row.get("waited_seconds") or 0.0) for row in finished_waits
            )
            if int(config.get("attempt_layout_version", 0)) >= 1:
                require(
                    starts_count + admission_count + provider_count
                    == len(finished_waits),
                    "rate-limit waits lack host completion records",
                )
                require(
                    abs(
                        float(result.get("infrastructure_wait_seconds") or 0.0)
                        - infrastructure_wait
                    ) < 1.0,
                    "result infrastructure wait does not match recovery trace",
                )
        except Exception as exc:
            errors.append(f"infrastructure wait trace: {type(exc).__name__}: {exc}")
    elif float(result.get("infrastructure_wait_seconds") or 0.0):
        errors.append("result reports infrastructure wait without a recovery trace")
    actions = int(metrics.get("primitive_actions") or 0)
    derived_eligible = not errors and is_checkpoint_eligible_termination(
        termination,
        primitive_actions=actions,
        game_wall_seconds=int(config.get("game_wall_seconds", 0)),
    )
    if termination in {"died", "ascended", "escaped", "quit", "environment_step_limit"}:
        require(bool(primitives) and bool(primitives[-1].get("terminated") or primitives[-1].get("truncated")),
                "natural/environment terminal lacks a terminal primitive")
    if termination == "environment_step_limit":
        require(len(primitives) == int(config.get("max_primitive_actions", 0)),
                "environment step limit ended at wrong action count")
    if termination == "actor_forfeit":
        forfeits = [row for row in trace if row.get("type") == "actor_forfeit"]
        require(
            len(forfeits) == 1 and isinstance(forfeits[0].get("reason"), str),
            "actor forfeit lacks exactly one reason-bearing trace marker",
        )
    if termination == "game_wall_time_limit":
        require(
            any(row.get("type") == "episode_truncated" and row.get("reason") == termination for row in trace),
            "wall-time termination is absent from trace",
        )
        elapsed = (
            float(result.get("finished_epoch_seconds") or 0.0)
            - float(result.get("started_epoch_seconds") or 0.0)
            - infrastructure_wait
        )
        require(
            elapsed >= float(config.get("game_wall_seconds", 0)),
            "game wall boundary was reached only by infrastructure wait",
        )
    if termination == "native_agent_repeated_clean_exit":
        errors.extend(
            "agent terminal evidence: " + message
            for message in _repeated_clean_exit_evidence_errors(
                result=result, trace=trace, events=events, invocations=invocations,
            )
        )
    derived_eligible = not errors and is_checkpoint_eligible_termination(
        termination,
        primitive_actions=actions,
        game_wall_seconds=int(config.get("game_wall_seconds", 0)),
    )

    retryable = False
    classification = "eligible" if derived_eligible else "terminal_ineligible"
    if not derived_eligible:
        if (
            actions == 0
            and termination == "native_agent_process_failure"
            and _explicit_terminal_rate_limit(events)
        ):
            retryable, classification = True, "retryable_explicit_rate_limit"
        elif actions == 0 and termination == "infrastructure_wait_deadline":
            retryable, classification = True, "retryable_infrastructure_deadline"
        elif actions > 0 and termination in {
            "native_agent_process_failure", "infrastructure_wait_deadline",
        }:
            classification = "post_start_failure_no_replay"

    receipt = {
        "schema_version": SCHEMA,
        "verification_policy_version": VERIFICATION_POLICY_VERSION,
        "verifier_source_sha256": expected_verifier_source_sha256(),
        "campaign": str(campaign_root),
        "model_tag": model_tag,
        "checkpoint": checkpoint,
        "repetition": repetition,
        "attempt": str(attempt_root),
        "eligible": derived_eligible,
        "retryable": retryable,
        "classification": classification,
        "termination": termination,
        "producer_eligibility": result.get("eligibility"),
        "errors": errors,
        "checks": checks,
        "result_sha256": _sha256(attempt_root / "result.json") if (attempt_root / "result.json").is_file() else None,
    }
    if receipt_path is not None:
        _atomic_json(Path(receipt_path), receipt)
    return receipt
