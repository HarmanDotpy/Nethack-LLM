"""Continuous per-model checkpoint supervisor for NetHack v4."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import time
from typing import Any, Sequence
import uuid

from .nethack_v4_agent import _atomic_json
from .nethack_v4_attempts import (
    VERIFICATION_POLICY_VERSION,
    control_directory,
    discover_attempts,
    load_host_retry_disposition,
    publish_selection,
    selected_attempt_path,
)
from .nethack_v4_reflection import main as reflection_main
from .nethack_v4_verifier import (
    is_checkpoint_eligible_termination,
    scheduled_seed,
    verify_game_attempt,
)
from .nethack_v3_protocol import inventory_manifest


def _copy_tree(source: Path, destination: Path) -> None:
    if destination.exists() or destination.is_symlink():
        raise RuntimeError(f"destination already exists: {destination}")
    shutil.copytree(source, destination, symlinks=False)


def _atomic_copy_tree(source: Path, destination: Path) -> None:
    if destination.exists() or destination.is_symlink():
        raise RuntimeError(f"destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = destination.parent / f".{destination.name}.stage-{uuid.uuid4().hex}"
    try:
        _copy_tree(source, staging)
        os.replace(staging, destination)
        descriptor = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def _game_paths(root: Path, checkpoint: int) -> list[Path]:
    games = root / "epochs" / f"epoch_{checkpoint:03d}" / "games"
    return [games / f"train_{index}" for index in range(10)]


def _selected_game_paths(root: Path, checkpoint: int) -> list[Path] | None:
    result: list[Path] = []
    for repetition in range(10):
        selected = selected_attempt_path(root, checkpoint, repetition)
        if selected is None:
            return None
        result.append(selected)
    return result


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _result_eligibility(
    path: Path,
    row: dict[str, Any],
    max_primitive_actions: int = 10_000,
) -> tuple[bool, str]:
    if row.get("schema_version") != "nethack-yippee-native-agent.v4":
        return False, "unexpected schema"
    environment = row.get("environment")
    if not isinstance(environment, dict) or environment.get("gym_id") != "NetHackChallenge-v0":
        return False, "environment is not NetHackChallenge-v0"
    metrics = row.get("metrics")
    required_metrics = {"max_score", "primitive_actions", "max_depth"}
    if not isinstance(metrics, dict) or not required_metrics.issubset(metrics):
        return False, "required metrics are absent"
    termination = str(row.get("termination") or "")
    if not is_checkpoint_eligible_termination(
        termination,
        primitive_actions=int(metrics["primitive_actions"]),
        game_wall_seconds=int(row.get("game_wall_seconds") or 0),
    ):
        eligibility = row.get("eligibility")
        return False, str(
            eligibility.get("reason", f"ineligible termination: {termination}")
            if isinstance(eligibility, dict)
            else f"ineligible termination: {termination}"
        )
    if int(metrics["primitive_actions"]) > max_primitive_actions:
        return False, "environment step ceiling exceeded"
    artifacts_path = path / "artifact_manifest.json"
    result_path = path / "result.json"
    if not artifacts_path.is_file():
        return False, "artifact manifest is absent"
    artifacts = json.loads(artifacts_path.read_text(encoding="utf-8"))
    if artifacts.get("result.json") != _sha256(result_path):
        return False, "result hash is not bound by artifact manifest"
    binding = row.get("native_workspace_binding")
    if not isinstance(binding, dict) or not binding.get(
        "source_inventory_manifest_sha256"
    ):
        return False, "source inventory binding is absent"
    return True, "eligible"


def _load_results(paths: list[Path]) -> list[dict[str, Any]] | None:
    results: list[dict[str, Any]] = []
    for path in paths:
        result = path / "result.json"
        if not result.is_file():
            return None
        row = json.loads(result.read_text(encoding="utf-8"))
        eligible, _reason = _result_eligibility(path, row)
        if not eligible:
            return None
        results.append(row)
    return results


def _unit_is_active_or_unknown(unit: str) -> bool:
    """Fail closed when systemd is too busy to answer an actor liveness probe."""

    if not unit:
        return False
    try:
        return subprocess.run(
            ["systemctl", "is-active", "--quiet", unit],
            check=False, timeout=30,
        ).returncode == 0
    except subprocess.TimeoutExpired:
        return True


def _resolve_attempts(
    *, campaign: Path, model_tag: str, checkpoint: int,
) -> tuple[list[Path] | None, dict[str, Any], list[int]]:
    """Verify/select completed attempts and identify safe retry launches."""

    config = json.loads((campaign / "campaign.json").read_text(encoding="utf-8"))
    model_root = campaign / model_tag
    max_attempts = int(config.get("max_infrastructure_attempts", 6))
    selected_paths: list[Path] = []
    retry_repetitions: list[int] = []
    status: dict[str, Any] = {}
    for repetition in range(10):
        slot_name = f"train_{repetition}"
        selected = selected_attempt_path(model_root, checkpoint, repetition)
        if selected is not None:
            selected_paths.append(selected)
            status[slot_name] = {"state": "selected", "path": str(selected)}
            continue

        attempts = discover_attempts(model_root, checkpoint, repetition)
        attempt_ids = {attempt_id for attempt_id, _path in attempts}
        ordinals = [
            int(attempt_id.removeprefix("attempt_"))
            for attempt_id in attempt_ids if attempt_id.startswith("attempt_")
        ]
        next_attempt_id = f"attempt_{max(ordinals, default=0) + 1:03d}"
        seed = scheduled_seed(config, checkpoint, repetition)
        replacement = config.get("replacement_seeds", {}).get(
            f"{model_tag}/{checkpoint}/{repetition}"
        )
        if isinstance(replacement, dict) and replacement.get("seed") is not None:
            seed = int(replacement["seed"])
        expected_seed_sha256 = hashlib.sha256(
            json.dumps(
                [seed, seed], ensure_ascii=True, separators=(",", ":"),
                sort_keys=True,
            ).encode()
        ).hexdigest()
        verified: list[tuple[str, Path, dict[str, Any]]] = []
        pending: list[tuple[str, Path]] = []
        for attempt_id, attempt_path in attempts:
            result_path = attempt_path / "result.json"
            if not result_path.is_file():
                pending.append((attempt_id, attempt_path))
                continue
            receipt_path = control_directory(
                model_root, checkpoint, repetition,
            ) / f"verification_{attempt_id}_{VERIFICATION_POLICY_VERSION}.json"
            receipt = verify_game_attempt(
                campaign=campaign,
                model_tag=model_tag,
                checkpoint=checkpoint,
                repetition=repetition,
                attempt=attempt_path,
                receipt_path=receipt_path,
            )
            verified.append((attempt_id, attempt_path, receipt))

        eligible = [item for item in verified if item[2]["eligible"]]
        if eligible:
            attempt_id, attempt_path, _receipt = eligible[0]
            verification_path = control_directory(
                model_root, checkpoint, repetition,
            ) / f"verification_{attempt_id}_{VERIFICATION_POLICY_VERSION}.json"
            publish_selection(
                campaign=campaign,
                model_tag=model_tag,
                checkpoint=checkpoint,
                repetition=repetition,
                attempt_id=attempt_id,
                attempt_path=attempt_path,
                verification_path=verification_path,
            )
            selected_paths.append(attempt_path)
            status[slot_name] = {
                "state": "selected", "attempt": attempt_id,
                "path": str(attempt_path),
            }
            continue

        active_pending: list[tuple[str, Path]] = []
        safe_prestart: list[tuple[str, Path]] = []
        safe_poststart: list[tuple[str, Path, dict[str, Any]]] = []
        consumed_poststart: list[tuple[str, Path, dict[str, Any]]] = []
        ambiguous_pending: list[tuple[str, Path]] = []
        for attempt_id, attempt_path in pending:
            dispatch = json.loads(
                (attempt_path / "dispatch.json").read_text(encoding="utf-8")
            ) if (attempt_path / "dispatch.json").is_file() else {}
            age = time.time() - float(dispatch.get("reserved_epoch_seconds", time.time()))
            unit = str(dispatch.get("unit") or "")
            active = _unit_is_active_or_unknown(unit)
            contents = {path.name for path in attempt_path.iterdir()}
            if active or age < 60:
                active_pending.append((attempt_id, attempt_path))
            elif contents in (
                {"dispatch.json"},
                {"dispatch.json", "workspace"},
            ) and not (attempt_path / "workspace").is_symlink():
                safe_prestart.append((attempt_id, attempt_path))
            elif disposition := load_host_retry_disposition(
                attempt_path, expected_seed_sha256=expected_seed_sha256,
            ):
                successor = disposition["authorized_successor_attempt_id"]
                if successor in attempt_ids:
                    consumed_poststart.append((attempt_id, attempt_path, disposition))
                elif successor == next_attempt_id:
                    safe_poststart.append((attempt_id, attempt_path, disposition))
                else:
                    ambiguous_pending.append((attempt_id, attempt_path))
            else:
                ambiguous_pending.append((attempt_id, attempt_path))
        if active_pending or ambiguous_pending:
            status[slot_name] = {
                "state": "pending_or_ambiguous",
                "active_attempts": [item[0] for item in active_pending],
                "ambiguous_attempts": [item[0] for item in ambiguous_pending],
            }
            continue
        if safe_prestart:
            if len(attempts) < max_attempts:
                retry_repetitions.append(repetition)
                status[slot_name] = {
                    "state": "retry_authorized",
                    "prior_attempt": safe_prestart[-1][0],
                    "classification": "retryable_local_prestart_dispatch_failure",
                }
            else:
                status[slot_name] = {
                    "state": "terminal_ineligible",
                    "classification": "prestart_attempts_exhausted",
                }
            continue

        if safe_poststart:
            if len(safe_poststart) != 1:
                status[slot_name] = {
                    "state": "pending_or_ambiguous",
                    "active_attempts": [],
                    "ambiguous_attempts": [item[0] for item in safe_poststart],
                }
            elif len(attempts) < max_attempts:
                retry_repetitions.append(repetition)
                attempt_id, _attempt_path, disposition = safe_poststart[-1]
                status[slot_name] = {
                    "state": "retry_authorized",
                    "prior_attempt": attempt_id,
                    "classification": "retryable_host_disposed_local_failure",
                    "disposition_path": disposition["authorization_path"],
                    "disposition_sha256": disposition["authorization_sha256"],
                }
            else:
                status[slot_name] = {
                    "state": "terminal_ineligible",
                    "classification": "poststart_attempts_exhausted",
                }
            continue

        if not attempts:
            retry_repetitions.append(repetition)
            status[slot_name] = {"state": "not_started"}
            continue

        latest = verified[-1][2] if verified else None
        disposed_verified = None
        if verified:
            attempt_id, attempt_path, _receipt = verified[-1]
            candidate = load_host_retry_disposition(
                attempt_path, expected_seed_sha256=expected_seed_sha256,
            )
            if (
                candidate is not None
                and candidate.get("authorized_successor_attempt_id")
                == next_attempt_id
            ):
                disposed_verified = (attempt_id, candidate)
        if disposed_verified is not None and len(attempts) < max_attempts:
            attempt_id, disposition = disposed_verified
            retry_repetitions.append(repetition)
            status[slot_name] = {
                "state": "retry_authorized",
                "prior_attempt": attempt_id,
                "classification": "retryable_host_disposed_local_failure",
                "disposition_path": disposition["authorization_path"],
                "disposition_sha256": disposition["authorization_sha256"],
            }
        elif latest and latest["retryable"] and len(attempts) < max_attempts:
            retry_repetitions.append(repetition)
            status[slot_name] = {
                "state": "retry_authorized",
                "prior_attempt": verified[-1][0],
                "classification": latest["classification"],
            }
        else:
            status[slot_name] = {
                "state": "terminal_ineligible",
                "attempts": [
                    {
                        "attempt": attempt_id,
                        "classification": receipt["classification"],
                        "errors": receipt["errors"],
                    }
                    for attempt_id, _path, receipt in verified
                ],
            }

    return (
        selected_paths if len(selected_paths) == 10 else None,
        status,
        retry_repetitions,
    )


def _next_reflection_attempt(epoch: Path) -> Path:
    root = epoch / "reflection_attempts"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    existing = [
        int(path.name.removeprefix("attempt_"))
        for path in root.glob("attempt_[0-9][0-9][0-9]") if path.is_dir()
    ]
    return root / f"attempt_{max(existing, default=0) + 1:03d}"


def _manifest_sha256(root: Path, *, checkpoint_prefix: int | None = None) -> str:
    manifest = inventory_manifest(root)
    if checkpoint_prefix is not None:
        allowed = {
            f"checkpoint_{index:03d}" for index in range(checkpoint_prefix + 1)
        }
        manifest = {
            relative: digest for relative, digest in manifest.items()
            if Path(relative).parts and Path(relative).parts[0] in allowed
        }
    return hashlib.sha256(
        json.dumps(
            manifest, sort_keys=True, separators=(",", ":"),
        ).encode()
    ).hexdigest()


def _validate_reflection_boundary(
    path: Path,
    *,
    campaign: Path | None = None,
    model_tag: str | None = None,
    checkpoint: int | None = None,
    model: str | None = None,
    transport: str | None = None,
    source_commit: str | None = None,
    input_inventory: Path | None = None,
    history: Path | None = None,
    games: Sequence[Path] | None = None,
    score_best_record: Path | None = None,
) -> None:
    completed_path = path / "COMPLETED.json"
    receipt_path = path / "reflection_receipt.json"
    completed = json.loads(completed_path.read_text(encoding="utf-8"))
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    if completed.get("status") != receipt.get("status"):
        raise RuntimeError(f"reflection completion status mismatch: {path}")
    if completed.get("reflection_receipt_sha256") != _sha256(receipt_path):
        raise RuntimeError(f"reflection receipt hash mismatch: {path}")
    manifest = receipt.get("inventory")
    if not isinstance(manifest, dict):
        raise RuntimeError(f"reflection inventory manifest absent: {path}")
    digest = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if digest != receipt.get("inventory_sha256"):
        raise RuntimeError(f"reflection inventory digest mismatch: {path}")
    if inventory_manifest(path / "final_inventory") != manifest:
        raise RuntimeError(f"reflection inventory contents mismatch: {path}")
    if campaign is None:
        return
    required_expectations = {
        "model_tag": model_tag,
        "checkpoint": checkpoint,
        "model": model,
        "transport": transport,
        "source_commit": source_commit,
    }
    missing = [key for key, value in required_expectations.items() if value is None]
    if missing:
        raise RuntimeError(
            "reflection promotion expectations are incomplete: "
            + ", ".join(sorted(missing))
        )
    expected = {
        "schema_version": "nethack-yippee-native-reflection.v6",
        "campaign": str(campaign.absolute()),
        "model_tag": model_tag,
        "checkpoint": checkpoint,
        "target_checkpoint": int(checkpoint) + 1,
        "model": model,
        "transport": transport,
        "runtime_source_commit": source_commit,
    }
    for key, value in expected.items():
        if receipt.get(key) != value:
            raise RuntimeError(
                f"reflection {key} mismatch: expected {value!r}, got {receipt.get(key)!r}"
            )
    if receipt.get("status") not in {"accepted", "rolled_back"}:
        raise RuntimeError(f"reflection status is invalid: {path}")
    if input_inventory is None or history is None or games is None:
        raise RuntimeError("reflection promotion expectations are incomplete")
    if receipt.get("input_inventory_sha256") != _manifest_sha256(input_inventory):
        raise RuntimeError(f"reflection input inventory mismatch: {path}")
    if receipt.get("history_manifest_sha256") != _manifest_sha256(
        history, checkpoint_prefix=int(checkpoint),
    ):
        raise RuntimeError(f"reflection history mismatch: {path}")
    expected_score_best = (
        _sha256(score_best_record)
        if score_best_record is not None and score_best_record.is_file() else None
    )
    if receipt.get("score_best_sha256") != expected_score_best:
        raise RuntimeError(f"reflection score-best record mismatch: {path}")
    expected_evidence = []
    for game in games:
        result = json.loads((game / "result.json").read_text(encoding="utf-8"))
        expected_evidence.append({
            "trajectory_id": str(result["episode_id"]),
            "result_sha256": _sha256(game / "result.json"),
            "artifact_manifest_sha256": (
                _sha256(game / "artifact_manifest.json")
                if (game / "artifact_manifest.json").is_file() else None
            ),
        })
    if receipt.get("game_evidence") != expected_evidence:
        raise RuntimeError(f"reflection game evidence mismatch: {path}")
    if receipt.get("trajectory_ids") != sorted(
        row["trajectory_id"] for row in expected_evidence
    ):
        raise RuntimeError(f"reflection trajectory IDs mismatch: {path}")
    execution_manifest = receipt.get("execution_evidence")
    if not isinstance(execution_manifest, dict) or not execution_manifest:
        raise RuntimeError(f"reflection execution evidence absent: {path}")
    if inventory_manifest(path / "execution_evidence") != execution_manifest:
        raise RuntimeError(f"reflection execution evidence mismatch: {path}")
    execution_digest = hashlib.sha256(
        json.dumps(
            execution_manifest, sort_keys=True, separators=(",", ":"),
        ).encode()
    ).hexdigest()
    if receipt.get("execution_evidence_sha256") != execution_digest:
        raise RuntimeError(f"reflection execution evidence digest mismatch: {path}")


def _completed_reflection_attempt(
    epoch: Path, **expectations: Any,
) -> Path | None:
    """Return the earliest already-complete valid attempt after a supervisor restart."""

    root = epoch / "reflection_attempts"
    for attempt in sorted(root.glob("attempt_[0-9][0-9][0-9]")):
        boundary = attempt / "published_boundary"
        if not (boundary / "COMPLETED.json").is_file():
            continue
        try:
            _validate_reflection_boundary(boundary, **expectations)
        except Exception:
            continue
        return boundary
    return None


def _summary(checkpoint: int, results: list[dict[str, Any]]) -> dict[str, Any]:
    scores = [int(row["metrics"]["max_score"]) for row in results]
    actions = [int(row["metrics"]["primitive_actions"]) for row in results]
    depths = [int(row["metrics"]["max_depth"]) for row in results]
    return {
        "schema_version": "nethack-yippee-native-checkpoint-summary.v4",
        "checkpoint": checkpoint,
        "games": len(results),
        "raw_score_mean": statistics.mean(scores),
        "raw_score_median": statistics.median(scores),
        "raw_score_max": max(scores),
        "raw_scores": scores,
        "primitive_actions_mean": statistics.mean(actions),
        "primitive_actions_total": sum(actions),
        "max_depth_mean": statistics.mean(depths),
        "max_depth_max": max(depths),
        "terminations": {
            reason: sum(row.get("termination") == reason for row in results)
            for reason in sorted({str(row.get("termination")) for row in results})
        },
    }


def _agent_executable(transport: str) -> str:
    if transport == "codex":
        value = shutil.which("codex", path="/usr/local/bin/codex_cli:/usr/bin:/bin")
    else:
        value = "/usr/local/bin/claude_code/claude"
    if not value:
        raise RuntimeError(f"{transport} executable unavailable")
    return str(Path(value).resolve())


def _select_champion(model_root: Path, checkpoint: int, summary: dict[str, Any]) -> dict[str, Any]:
    path = model_root / "champion.json"
    candidate = {
        "checkpoint": checkpoint,
        "mean_raw_score": summary["raw_score_mean"],
        "inventory": str(
            model_root / "checkpoints" / f"checkpoint_{checkpoint:03d}" / "inventory"
        ),
    }
    if path.is_file():
        current = json.loads(path.read_text(encoding="utf-8"))
        selected = candidate if candidate["mean_raw_score"] > current["mean_raw_score"] else current
    else:
        selected = candidate
    _atomic_json(path, selected)
    return selected


def _checkpoint_bounds(config: dict[str, Any]) -> tuple[int, int]:
    start = int(config.get("start_checkpoint", 0))
    final = int(config.get("final_checkpoint", 20))
    if not 0 <= start <= final:
        raise RuntimeError(f"invalid checkpoint bounds: {start}..{final}")
    configured = config.get("checkpoints")
    expected = list(range(start, final + 1))
    if configured is not None and configured != expected:
        raise RuntimeError(
            f"checkpoint schedule differs from declared bounds: {configured!r}"
        )
    return start, final


def _supervise_model_locked(args: argparse.Namespace) -> int:
    campaign = Path(args.campaign).absolute()
    config = json.loads((campaign / "campaign.json").read_text(encoding="utf-8"))
    if args.model_tag not in config["models"]:
        raise RuntimeError(f"unknown model tag: {args.model_tag}")
    transport, model = config["models"][args.model_tag]
    model_root = campaign / args.model_tag
    state_path = model_root / "supervisor_state.json"
    start_checkpoint, final_checkpoint = _checkpoint_bounds(config)
    checkpoint = start_checkpoint
    while checkpoint <= final_checkpoint:
        paths, slot_status, retry_repetitions = _resolve_attempts(
            campaign=campaign, model_tag=args.model_tag, checkpoint=checkpoint,
        )
        results = (
            [json.loads((path / "result.json").read_text(encoding="utf-8")) for path in paths]
            if paths is not None else None
        )
        if results is None or paths is None:
            complete = sum(row["state"] == "selected" for row in slot_status.values())
            _atomic_json(state_path, {
                "model": args.model_tag, "checkpoint": checkpoint,
                "phase": "evaluation", "complete": complete,
                "slots": slot_status, "updated_epoch_seconds": time.time(),
            })
            for repetition in retry_repetitions:
                launch_args = [
                    args.checkpoint_launcher, args.model_tag, str(checkpoint),
                    str(campaign),
                    f"nhv4-{args.model_tag}-cp{checkpoint:02d}-r{repetition}-"
                    f"{int(time.time())}",
                    str(repetition),
                ]
                slot = slot_status[f"train_{repetition}"]
                if slot.get("disposition_path"):
                    launch_args.extend([
                        slot["disposition_path"],
                        slot["disposition_sha256"],
                        slot["prior_attempt"],
                    ])
                subprocess.run(launch_args, check=True)
            time.sleep(30)
            continue
        epoch = model_root / "epochs" / f"epoch_{checkpoint:03d}"
        summary_path = epoch / "summary.json"
        summary = _summary(checkpoint, results)
        if not summary_path.exists():
            _atomic_json(summary_path, summary)
        score_best = _select_champion(model_root, checkpoint, summary)
        runtime_source_commit = str(
            config.get("active_runtime_source_commit") or config["source_commit"]
        )
        history = model_root / "history" / f"checkpoint_{checkpoint:03d}"
        if not history.exists():
            staging = history.parent / f".{history.name}.stage-{uuid.uuid4().hex}"
            staging.mkdir(parents=True, mode=0o700)
            _atomic_json(staging / "train_summary.json", summary)
            _atomic_json(staging / "score_best.json", score_best)
            _atomic_json(staging / "reflection_runtime.json", {
                "source_commit": runtime_source_commit,
            })
            _copy_tree(
                model_root / "checkpoints" / f"checkpoint_{checkpoint:03d}" / "inventory",
                staging / "inventory",
            )
            history.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.replace(staging, history)
        elif not (history / "score_best.json").is_file():
            _atomic_json(history / "score_best.json", score_best)
        reflection_runtime = history / "reflection_runtime.json"
        if not reflection_runtime.is_file():
            _atomic_json(reflection_runtime, {"source_commit": runtime_source_commit})
        runtime_source_commit = str(
            json.loads(reflection_runtime.read_text(encoding="utf-8"))["source_commit"]
        )
        if checkpoint == final_checkpoint:
            _atomic_json(state_path, {
                "model": args.model_tag, "checkpoint": checkpoint,
                "phase": "complete", "complete": 10,
                "score_best": score_best, "updated_epoch_seconds": time.time(),
            })
            return 0
        reflection = epoch / "reflection"
        published = reflection / "published_boundary"
        completed = published / "COMPLETED.json"
        if not completed.is_file():
            _atomic_json(state_path, {
                "model": args.model_tag, "checkpoint": checkpoint,
                "phase": "reflection", "complete": 10,
                "score_best": score_best, "updated_epoch_seconds": time.time(),
            })
            latest_inventory = (
                model_root / "checkpoints" / f"checkpoint_{checkpoint:03d}"
                / "inventory"
            )
            expectations = {
                "campaign": campaign,
                "model_tag": args.model_tag,
                "checkpoint": checkpoint,
                "model": model,
                "transport": transport,
                "source_commit": runtime_source_commit,
                "input_inventory": latest_inventory,
                "history": model_root / "history",
                "games": paths,
                "score_best_record": history / "score_best.json",
            }
            recovered_boundary = _completed_reflection_attempt(
                epoch, **expectations,
            )
            if recovered_boundary is not None:
                reflection.mkdir(parents=True, exist_ok=True, mode=0o700)
                _atomic_copy_tree(recovered_boundary, published)
                continue
            attempt = _next_reflection_attempt(epoch)
            reflection_args = [
                "--output-dir", str(attempt),
                "--champion-inventory", str(latest_inventory),
                "--history", str(model_root / "history"),
                "--score-best-record", str(history / "score_best.json"),
                "--checkpoint", str(checkpoint),
                "--model", model,
                "--model-tag", args.model_tag,
                "--transport", transport,
                "--campaign", str(campaign),
                "--source-commit", runtime_source_commit,
                "--agent-executable", _agent_executable(transport),
                "--max-total-attempts", str(
                    int(config.get("reflection_max_total_attempts", 7))
                ),
            ]
            if config.get("filesystem_isolation", False):
                reflection_args.append("--filesystem-isolation")
            for game in paths:
                reflection_args.extend(["--game", str(game)])
            reflection_return_code = reflection_main(reflection_args)
            if reflection_return_code:
                _atomic_json(state_path, {
                    "model": args.model_tag, "checkpoint": checkpoint,
                    "phase": "reflection_retry", "complete": 10,
                    "reflection_attempt": str(attempt),
                    "return_code": reflection_return_code,
                    "updated_epoch_seconds": time.time(),
                })
                time.sleep(30)
                continue
            attempt_boundary = attempt / "published_boundary"
            _validate_reflection_boundary(attempt_boundary, **expectations)
            reflection.mkdir(parents=True, exist_ok=True, mode=0o700)
            _atomic_copy_tree(attempt_boundary, published)
        latest_inventory = (
            model_root / "checkpoints" / f"checkpoint_{checkpoint:03d}"
            / "inventory"
        )
        _validate_reflection_boundary(
            published,
            campaign=campaign,
            model_tag=args.model_tag,
            checkpoint=checkpoint,
            model=model,
            transport=transport,
            source_commit=runtime_source_commit,
            input_inventory=latest_inventory,
            history=model_root / "history",
            games=paths,
            score_best_record=(
                model_root / "history" / f"checkpoint_{checkpoint:03d}"
                / "score_best.json"
            ),
        )
        next_inventory = (
            model_root / "checkpoints" / f"checkpoint_{checkpoint + 1:03d}" / "inventory"
        )
        if not next_inventory.exists():
            _atomic_copy_tree(published / "final_inventory", next_inventory)
        checkpoint += 1
    return 0


def supervise_model(args: argparse.Namespace) -> int:
    campaign = Path(args.campaign).absolute()
    lock_path = campaign / args.model_tag / ".supervisor.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock_path.open("a+") as lock:
        os.chmod(lock_path, 0o600)
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"another supervisor owns {args.model_tag}: {lock_path}"
            ) from exc
        return _supervise_model_locked(args)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--campaign", required=True)
    parser.add_argument("--model-tag", required=True)
    parser.add_argument("--checkpoint-launcher", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    return supervise_model(_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
