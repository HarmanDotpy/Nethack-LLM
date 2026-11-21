from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from nethack_llm.nethack_v4_attempts import (
    VERIFICATION_POLICY_VERSION,
    VERIFICATION_SCHEMA,
    expected_verifier_source_sha256,
    publish_selection,
    reserve_attempt,
    selected_attempt_path,
)


def _campaign(root: Path) -> None:
    root.mkdir()
    (root / "campaign.json").write_text(json.dumps({"unit_prefix": "test-nhv4"}))


def test_attempts_are_immutable_numbered_directories(tmp_path: Path) -> None:
    campaign = tmp_path / "campaign"
    _campaign(campaign)
    first = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=2, repetition=4, batch="one",
    )
    second = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=2, repetition=4, batch="two",
    )
    assert first["attempt_id"] == "attempt_001"
    assert second["attempt_id"] == "attempt_002"
    assert Path(first["output"]).is_dir()
    assert json.loads((Path(first["output"]) / "dispatch.json").read_text())[
        "unit"
    ] == first["unit"]


def test_selected_attempt_is_single_assignment_and_hash_bound(tmp_path: Path) -> None:
    campaign = tmp_path / "campaign"
    _campaign(campaign)
    first = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0, batch="one",
    )
    attempt = Path(first["output"])
    (attempt / "result.json").write_text('{"ok":true}\n')
    workspace = attempt / "workspace"
    workspace.mkdir()
    state = workspace / "state.txt"
    state.write_text("sealed\n")
    workspace_manifest = {
        "state.txt": hashlib.sha256(state.read_bytes()).hexdigest(),
    }
    workspace_digest = hashlib.sha256(json.dumps(
        workspace_manifest, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
    ).encode()).hexdigest()
    artifacts = {
        name: hashlib.sha256(path.read_bytes()).hexdigest()
        for name in ("dispatch.json", "result.json")
        if (path := attempt / name).is_file()
    }
    artifact_manifest = attempt / "artifact_manifest.json"
    artifact_manifest.write_text(json.dumps(artifacts))
    verification = tmp_path / "verification.json"
    verification.write_text(json.dumps({
        "schema_version": VERIFICATION_SCHEMA,
        "verification_policy_version": VERIFICATION_POLICY_VERSION,
        "verifier_source_sha256": expected_verifier_source_sha256(),
        "eligible": True,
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
    }))
    selected = publish_selection(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
        attempt_id=first["attempt_id"], attempt_path=attempt,
        verification_path=verification,
    )
    assert selected_attempt_path(campaign / "sol", 0, 0) == attempt.resolve()
    assert publish_selection(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
        attempt_id=first["attempt_id"], attempt_path=attempt,
        verification_path=verification,
    ) == selected
    valid_verification = json.loads(verification.read_text())
    for field, value, message in (
        ("schema_version", "stale", "schema"),
        ("verification_policy_version", "stale", "policy"),
        ("verifier_source_sha256", "0" * 64, "source"),
    ):
        stale = {**valid_verification, field: value}
        verification.write_text(json.dumps(stale))
        with pytest.raises(RuntimeError, match=message):
            publish_selection(
                campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
                attempt_id=first["attempt_id"], attempt_path=attempt,
                verification_path=verification,
            )
    verification.write_text(json.dumps(valid_verification))
    state.write_text("changed\n")
    with pytest.raises(RuntimeError, match="selected workspace changed"):
        selected_attempt_path(campaign / "sol", 0, 0)
    state.write_text("sealed\n")
    (attempt / "result.json").write_text('{"ok":false}\n')
    with pytest.raises(RuntimeError, match="selected result changed"):
        selected_attempt_path(campaign / "sol", 0, 0)


def test_publication_rechecks_every_bound_artifact(tmp_path: Path) -> None:
    campaign = tmp_path / "campaign"
    _campaign(campaign)
    reservation = reserve_attempt(
        campaign=campaign, model_tag="sol", checkpoint=0, repetition=0, batch="one",
    )
    attempt = Path(reservation["output"])
    (attempt / "result.json").write_text('{"ok":true}\n')
    (attempt / "trace.jsonl").write_text('{"event":1}\n')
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
        name: hashlib.sha256((attempt / name).read_bytes()).hexdigest()
        for name in ("dispatch.json", "result.json", "trace.jsonl")
    }
    artifact_manifest = attempt / "artifact_manifest.json"
    artifact_manifest.write_text(json.dumps(artifacts))
    verification = tmp_path / "verification.json"
    verification.write_text(json.dumps({
        "schema_version": VERIFICATION_SCHEMA,
        "verification_policy_version": VERIFICATION_POLICY_VERSION,
        "verifier_source_sha256": expected_verifier_source_sha256(),
        "eligible": True,
        "attempt": str(attempt.resolve()),
        "result_sha256": artifacts["result.json"],
        "checks": {
            "artifact_manifest_sha256": hashlib.sha256(
                artifact_manifest.read_bytes()
            ).hexdigest(),
            "final_workspace_manifest_sha256": workspace_digest,
        },
    }))
    (attempt / "trace.jsonl").write_text('{"event":2}\n')
    with pytest.raises(RuntimeError, match="selected artifact changed"):
        publish_selection(
            campaign=campaign, model_tag="sol", checkpoint=0, repetition=0,
            attempt_id=reservation["attempt_id"], attempt_path=attempt,
            verification_path=verification,
        )
