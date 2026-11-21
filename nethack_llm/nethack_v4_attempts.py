"""Immutable attempt and selected-result bookkeeping for NetHack v4."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import time
from typing import Any, Sequence


SELECTION_SCHEMA = "nethack-yippee-native-selected-attempt.v1"
DISPATCH_SCHEMA = "nethack-yippee-native-attempt-dispatch.v1"
VERIFICATION_SCHEMA = "nethack-yippee-native-verification.v2"
VERIFICATION_POLICY_VERSION = "agent-terminal-v2"
HOST_RETRY_DISPOSITION_ROOT = Path("/var/lib/nethack-v4-retry-dispositions")


def expected_verifier_source_sha256() -> str:
    return _sha256(Path(__file__).with_name("nethack_v4_verifier.py"))
HOST_RETRY_DISPOSITION_SCHEMA = "nethack-v4-host-retry-disposition.v1"
HOST_RETRY_REQUIRED_EVIDENCE = frozenset({
    "agent_events.jsonl",
    "agent_invocations.jsonl",
    "dispatch.json",
    "game_trace.jsonl",
    "launch_manifest.json",
    "nh_http_trace.jsonl",
    "state.json",
})


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _workspace_manifest_sha256(root: Path) -> str:
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError(f"selected workspace is unsafe or absent: {root}")
    manifest: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        mode = path.lstat().st_mode
        relative = path.relative_to(root).as_posix()
        if stat.S_ISLNK(mode):
            raise RuntimeError(f"symlink in selected workspace: {relative}")
        if path.is_dir():
            continue
        if not stat.S_ISREG(mode) or path.stat().st_nlink != 1:
            raise RuntimeError(f"unsafe file in selected workspace: {relative}")
        manifest[relative] = _sha256(path)
    return hashlib.sha256(
        json.dumps(
            manifest, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
        ).encode()
    ).hexdigest()


def _attempt_manifest_sha256(root: Path) -> str:
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError(f"retry attempt is unsafe or absent: {root}")
    resolved_root = root.resolve()
    manifest: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        mode = path.lstat().st_mode
        relative = path.relative_to(root).as_posix()
        if stat.S_ISLNK(mode):
            try:
                target = path.resolve(strict=True)
                target.relative_to(resolved_root)
            except (FileNotFoundError, OSError, ValueError):
                raise RuntimeError(
                    f"unsafe symlink in retry attempt: {relative}"
                ) from None
            if not target.is_file():
                raise RuntimeError(
                    f"non-file symlink in retry attempt: {relative}"
                )
            manifest[relative] = hashlib.sha256(
                json.dumps(
                    {
                        "link": os.readlink(path),
                        "target_sha256": _sha256(target),
                    },
                    ensure_ascii=True,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            continue
        if path.is_dir():
            continue
        if not stat.S_ISREG(mode) or path.stat().st_nlink != 1:
            raise RuntimeError(f"unsafe file in retry attempt: {relative}")
        manifest[relative] = _sha256(path)
    return hashlib.sha256(
        json.dumps(
            manifest, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
        ).encode()
    ).hexdigest()


def _trusted_host_file(path: Path) -> bool:
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(HOST_RETRY_DISPOSITION_ROOT.resolve(strict=True))
        metadata = resolved.stat()
    except (FileNotFoundError, OSError, ValueError):
        return False
    return (
        resolved.is_file()
        and metadata.st_uid == 0
        and metadata.st_gid == 0
        and metadata.st_mode & 0o022 == 0
    )


def _is_started_read_only_stats_command(event: dict[str, Any]) -> bool:
    """Recognize the one read-only local tool wait that is safe to replace."""

    if event.get("type") != "item.started":
        return False
    item = event.get("item") or {}
    if item.get("type") != "command_execution":
        return False
    try:
        command = shlex.split(str(item.get("command") or ""))
        if command == ["./nh.sh", "stats"]:
            return True
        return (
            len(command) == 3
            and command[0] in {"bash", "/bin/bash"}
            and command[1] == "-lc"
            and shlex.split(command[2]) == ["./nh.sh", "stats"]
        )
    except ValueError:
        return False


def _is_attested_synchronized_local_sigterm(
    attempt: Path,
    row: dict[str, Any],
    *,
    expected_seed_sha256: str,
) -> bool:
    """Validate an exact cohort-wide local SIGTERM, never an isolated 143."""

    peers = row.get("synchronized_local_sigterm_cohort")
    if not isinstance(peers, list) or len(peers) < 3:
        return False
    current_dispatch = json.loads(
        (attempt / "dispatch.json").read_text(encoding="utf-8")
    )
    cohort_key = (
        current_dispatch.get("campaign"),
        current_dispatch.get("checkpoint"),
        current_dispatch.get("model_tag"),
    )
    seen: set[Path] = set()
    completed_at: list[float] = []
    current_seen = False
    for peer_row in peers:
        if not isinstance(peer_row, dict):
            return False
        peer = Path(str(peer_row.get("attempt") or "")).resolve()
        if peer in seen or not peer.is_dir():
            return False
        seen.add(peer)
        evidence = peer_row.get("evidence_sha256")
        if (
            not isinstance(evidence, dict)
            or set(evidence) != HOST_RETRY_REQUIRED_EVIDENCE
        ):
            return False
        for relative, expected in evidence.items():
            candidate = (peer / relative).resolve()
            candidate.relative_to(peer)
            if not candidate.is_file() or _sha256(candidate) != expected:
                return False
        result_path = peer / "result.json"
        if (
            not result_path.is_file()
            or peer_row.get("result_sha256") != _sha256(result_path)
            or peer_row.get("attempt_manifest_sha256")
            != _attempt_manifest_sha256(peer)
        ):
            return False
        launch = json.loads(
            (peer / "launch_manifest.json").read_text(encoding="utf-8")
        )
        dispatch = json.loads((peer / "dispatch.json").read_text(encoding="utf-8"))
        result = json.loads(result_path.read_text(encoding="utf-8"))
        state = json.loads((peer / "state.json").read_text(encoding="utf-8"))
        invocations = [
            json.loads(line)
            for line in (peer / "agent_invocations.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
            if line.strip()
        ]
        events = [
            json.loads(line)
            for line in (peer / "agent_events.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
            if line.strip()
        ]
        trace = [
            json.loads(line)
            for line in (peer / "game_trace.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
            if line.strip()
        ]
        seal = result.get("workspace_seal") or {}
        metrics = result.get("metrics") or {}
        state_metrics = state.get("metrics") or {}
        last_invocation = invocations[-1] if invocations else {}
        terminal = events[-1] if events else {}
        terminal_item = terminal.get("item") or {}
        last_trace = trace[-1] if trace else {}
        peer_key = (
            dispatch.get("campaign"),
            dispatch.get("checkpoint"),
            dispatch.get("model_tag"),
        )
        seed_sha256 = peer_row.get("seed_sha256")
        if (
            peer_key != cohort_key
            or launch.get("checkpoint") != cohort_key[1]
            or launch.get("model_tag") != cohort_key[2]
            or launch.get("seed_sha256") != seed_sha256
            or result.get("seed_sha256") != seed_sha256
            or result.get("termination") != "native_agent_process_failure"
            or result.get("return_code") != 143
            or seal.get("remaining_descendants") != []
            or seal.get("manifest_quiesced") is not True
            or state.get("phase") != "finished"
            or state.get("termination") != "native_agent_process_failure"
            or state.get("outcome") != "truncated"
            or any(
                value is not False
                for value in (
                    metrics.get("died"), metrics.get("ascended"),
                    metrics.get("escaped"), metrics.get("quit"),
                    state_metrics.get("died"), state_metrics.get("ascended"),
                    state_metrics.get("escaped"), state_metrics.get("quit"),
                )
            )
            or int(metrics.get("primitive_actions", 0)) <= 0
            or last_invocation.get("record_type") != "complete"
            or last_invocation.get("return_code") != 143
            or int(last_invocation.get("action_delta", 0)) <= 0
            or last_invocation.get("controller_finished") is not False
            or last_invocation.get("termination") is not None
            or terminal.get("type") not in {"item.started", "item.completed"}
            or terminal_item.get("type") != "command_execution"
            or last_trace.get("type") != "episode_truncated"
            or last_trace.get("reason") != "native_agent_process_failure"
        ):
            return False
        completed_at.append(float(last_invocation.get("epoch_seconds")))
        if peer == attempt:
            current_seen = True
            if seed_sha256 != expected_seed_sha256:
                return False
    return (
        current_seen
        and max(completed_at) - min(completed_at) <= 5.0
        and row.get("processes_quiescent") is True
    )


def _is_failed_read_only_stats_command(event: dict[str, Any]) -> bool:
    """Recognize a completed stats poll that proved the local server was gone."""

    if event.get("type") != "item.completed":
        return False
    item = event.get("item") or {}
    if (
        item.get("type") != "command_execution"
        or item.get("status") != "failed"
        or int(item.get("exit_code", 0)) == 0
        or not _is_started_read_only_stats_command({
            "type": "item.started",
            "item": {
                "type": "command_execution",
                "command": item.get("command"),
            },
        })
    ):
        return False
    output = str(item.get("aggregated_output") or "")
    return (
        "Failed to connect to 127.0.0.1" in output
        or (
            "json.decoder.JSONDecodeError" in output
            and "Expecting value: line 1 column 1" in output
        )
    )


def _has_unfinished_local_command(events: list[dict[str, Any]]) -> bool:
    """Recognize a sealed Codex turn stalled only on one local command."""

    pending: set[str] = set()
    for event in events:
        item = event.get("item") or {}
        item_id = str(item.get("id") or "")
        if not item_id:
            continue
        if (
            event.get("type") == "item.started"
            and item.get("type") == "command_execution"
        ):
            pending.add(item_id)
        elif event.get("type") == "item.completed":
            pending.discard(item_id)
    terminal_item = (events[-1].get("item") or {}) if events else {}
    return (
        len(pending) == 1
        and events[-1].get("type") == "item.completed"
        and terminal_item.get("type") == "agent_message"
        and not any(event.get("type") == "result" for event in events)
    )


def _is_bounded_claude_stats_poll(event: dict[str, Any]) -> bool:
    """Recognize the bounded localhost-only poll used after server loss."""

    if event.get("type") != "assistant":
        return False
    content = (event.get("message") or {}).get("content") or []
    commands = [
        str(item.get("input", {}).get("command") or "")
        for item in content
        if isinstance(item, dict)
        and item.get("type") == "tool_use"
        and item.get("name") == "Bash"
    ]
    if len(commands) != 1:
        return False
    command = commands[0]
    legacy_poll = re.fullmatch(
            r"for i in (?:1 2 3 4 5 6 7 8 9|\$\(seq 1 9\)); do "
            r"sleep 60; \./nh\.sh stats >/tmp/s\.txt 2>&1(?: \|\| true)?; "
            r"if ! grep -q -e refused -e Empty(?: -e Failed)? /tmp/s\.txt; "
            r"then tail -3 /tmp/s\.txt; break; fi; echo \"try \$i down\"; "
            r"done(?:; true)?",
            command,
    )
    short_poll = re.fullmatch(
        r"for i in 1 2 3 4 5; do sleep 90; "
        r"if \./nh\.sh stats >/tmp/st 2>&1; then tail -3 /tmp/st; break; "
        r"else echo \"fail \$i: \$\(head -1 /tmp/st\)\"; fi; done",
        command,
    )
    compact_poll = re.fullmatch(
        r"for i in 1 2 3 4; do sleep 60; "
        r"if \./nh\.sh stats >/tmp/s\.txt 2>&1; "
        r"then cat /tmp/s\.txt \| tail -5; break; "
        r"else echo \"down \$i\"; fi; done",
        command,
    )
    final_probe = command == "sleep 300; ./nh.sh stats 2>&1 | head -2"
    return bool(legacy_poll or short_poll or compact_poll or final_probe)


def _is_completed_claude_server_probe(events: list[dict[str, Any]]) -> bool:
    """Recognize a completed, read-only probe after the game server vanished."""

    terminal = events[-1]
    content = ((terminal.get("message") or {}).get("content") or [])
    tool_result = content[0] if len(content) == 1 else {}
    if not (
        terminal.get("type") == "user"
        and isinstance(tool_result, dict)
        and tool_result.get("type") == "tool_result"
        and tool_result.get("is_error") is False
    ):
        return False
    output = str(tool_result.get("content") or "")
    if not re.fullmatch(
        r"curl: \(7\) Failed to connect to 127\.0\.0\.1 port [0-9]+: "
        r"Connection refused\nTraceback \(most recent call last\):\n"
        r"  File \"<string>\", line 3, in <module>",
        output,
    ):
        return False
    prior_command = next(
        (event for event in reversed(events[:-1]) if event.get("type") == "assistant"),
        {},
    )
    content = (prior_command.get("message") or {}).get("content") or []
    commands = [
        str(item.get("input", {}).get("command") or "")
        for item in content
        if isinstance(item, dict)
        and item.get("type") == "tool_use"
        and item.get("name") == "Bash"
    ]
    return commands == ["sleep 280; ./nh.sh look 2>&1 | head -3"]


def _is_stopped_server_loss_result(
    events: list[dict[str, Any]], tool_result: dict[str, Any],
) -> bool:
    output = str(tool_result.get("content") or "")
    if output == "Exit code 137":
        return True
    lines = output.splitlines()
    recognized_output = bool(
        lines
        and lines[0] == "Exit code 137"
            and all(
                re.fullmatch(r"try [1-9] down", line)
                or re.fullmatch(r"fail [1-5]: curl: \(7\) Failed to connect to 127\.0\.0\.1.*", line)
                or re.fullmatch(r"down [1-4]", line)
                for line in lines[1:]
            )
    )
    if not recognized_output:
        return False
    prior_command = next(
        (event for event in reversed(events[:-2]) if event.get("type") == "assistant"),
        {},
    )
    return _is_bounded_claude_stats_poll(prior_command)


def load_host_retry_disposition(
    attempt: Path, *, expected_seed_sha256: str,
) -> dict[str, Any] | None:
    """Load an exact root-owned authorization for one same-seed successor."""

    attempt = attempt.resolve()
    key = hashlib.sha256(str(attempt).encode()).hexdigest()
    path = HOST_RETRY_DISPOSITION_ROOT / f"{key}.json"
    if not _trusted_host_file(path):
        return None
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        if row.get("schema_version") != HOST_RETRY_DISPOSITION_SCHEMA:
            return None
        if Path(str(row.get("attempt"))).resolve() != attempt:
            return None
        if row.get("retry_safe") is not True or row.get("seed_policy") != "same_seed":
            return None
        if row.get("seed_sha256") != expected_seed_sha256:
            return None
        launch = json.loads((attempt / "launch_manifest.json").read_text(encoding="utf-8"))
        if launch.get("seed_sha256") != expected_seed_sha256:
            return None
        pre_game_inactivity = row.get("local_pre_game_inactivity_retry") is True
        required_evidence = HOST_RETRY_REQUIRED_EVIDENCE
        if pre_game_inactivity:
            required_evidence = required_evidence - {"nh_http_trace.jsonl"}
            if (
                row.get("absent_evidence") != ["nh_http_trace.jsonl"]
                or (attempt / "nh_http_trace.jsonl").exists()
            ):
                return None
        evidence = row.get("evidence_sha256")
        if not isinstance(evidence, dict) or set(evidence) != required_evidence:
            return None
        for relative, expected in evidence.items():
            candidate = (attempt / relative).resolve()
            candidate.relative_to(attempt)
            if not candidate.is_file() or _sha256(candidate) != expected:
                return None
        if row.get("attempt_manifest_sha256") != _attempt_manifest_sha256(attempt):
            return None
        events = [
            json.loads(line)
            for line in (attempt / "agent_events.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
            if line.strip()
        ]
        terminal = events[-1]
        successful_provider_return = (
            terminal.get("type") == "result"
            and terminal.get("subtype") == "success"
            and terminal.get("is_error") is False
        )
        sealed_local_inactivity = False
        if row.get("local_inactivity_retry") is True:
            result_path = attempt / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            seal = result.get("workspace_seal") or {}
            sealed_local_inactivity = (
                row.get("result_sha256") == _sha256(result_path)
                and result.get("termination") == "native_agent_inactivity_limit"
                and seal.get("remaining_descendants") == []
                and seal.get("manifest_quiesced") is True
                and (
                    (
                        terminal.get("type") == "item.completed"
                        and (terminal.get("item") or {}).get("type")
                        == "command_execution"
                    )
                    or _is_started_read_only_stats_command(terminal)
                    or (
                        row.get("local_unfinished_command_retry") is True
                        and _has_unfinished_local_command(events)
                    )
                )
            )
        sealed_pre_game_inactivity = False
        if pre_game_inactivity:
            result_path = attempt / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            state = json.loads((attempt / "state.json").read_text(encoding="utf-8"))
            invocations = [
                json.loads(line)
                for line in (attempt / "agent_invocations.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.strip()
            ]
            trace = [
                json.loads(line)
                for line in (attempt / "game_trace.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.strip()
            ]
            seal = result.get("workspace_seal") or {}
            metrics = state.get("metrics") or {}
            result_metrics = result.get("metrics") or {}
            sealed_pre_game_inactivity = (
                row.get("result_sha256") == _sha256(result_path)
                and result.get("termination") == "native_agent_inactivity_limit"
                and result.get("return_code") == -15
                and result.get("agent_invocations") == 1
                and result.get("session_id_sha256") is None
                and seal.get("remaining_descendants") == []
                and seal.get("manifest_quiesced") is True
                and state.get("phase") == "finished"
                and state.get("termination") == "native_agent_inactivity_limit"
                and state.get("request_count") == 0
                and state.get("reset_count") == 0
                and metrics.get("primitive_actions") == 0
                and result_metrics.get("primitive_actions") == 0
                and len(events) == 2
                and events[0].get("type") == "thread.started"
                and isinstance(events[0].get("thread_id"), str)
                and bool(events[0]["thread_id"])
                and events[1].get("type") == "turn.started"
                and len(invocations) == 2
                and invocations[0].get("record_type") == "start"
                and invocations[0].get("invocation") == 1
                and invocations[0].get("session_id_sha256") is None
                and invocations[1].get("record_type") == "complete"
                and invocations[1].get("invocation") == 1
                and invocations[1].get("return_code") == -15
                and invocations[1].get("action_delta") == 0
                and invocations[1].get("before_actions") == 0
                and invocations[1].get("after_actions") == 0
                and invocations[1].get("controller_finished") is True
                and invocations[1].get("termination")
                == "native_agent_inactivity_limit"
                and invocations[1].get("session_id_sha256") is None
                and len(trace) == 1
                and trace[0].get("type") == "episode_truncated"
                and trace[0].get("reason") == "native_agent_inactivity_limit"
                and (trace[0].get("metrics") or {}).get("primitive_actions") == 0
            )
        sealed_local_server_loss = False
        if row.get("local_server_loss_retry") is True:
            prior = events[-2] if len(events) > 1 else {}
            content = ((terminal.get("message") or {}).get("content") or [])
            tool_result = content[0] if len(content) == 1 else {}
            sealed_local_server_loss = (
                not (attempt / "result.json").exists()
                and (
                    (
                        prior.get("type") == "system"
                        and prior.get("subtype") == "task_notification"
                        and prior.get("status") == "stopped"
                        and terminal.get("type") == "user"
                        and isinstance(tool_result, dict)
                        and tool_result.get("type") == "tool_result"
                        and tool_result.get("is_error") is True
                        and _is_stopped_server_loss_result(events, tool_result)
                    )
                    or _is_completed_claude_server_probe(events)
                )
            )
        sealed_local_server_loss_clean_exit = False
        if row.get("local_server_loss_clean_exit_retry") is True:
            state = json.loads((attempt / "state.json").read_text(encoding="utf-8"))
            http_rows = [
                json.loads(line)
                for line in (attempt / "nh_http_trace.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.strip()
            ]
            last_command = next(
                (
                    event for event in reversed(events)
                    if event.get("type") == "item.completed"
                    and (event.get("item") or {}).get("type")
                    == "command_execution"
                ),
                {},
            )
            metrics = state.get("metrics") or {}
            last_http = http_rows[-1] if http_rows else {}
            response = last_http.get("response") or {}
            stats = response.get("stats") or {}
            last_http_is_nonterminal = (
                last_http.get("status") == 200
                and stats.get("game_over") is False
                and (
                    (
                        last_http.get("method") == "GET"
                        and last_http.get("path") == "/stats"
                    )
                    or (
                        last_http.get("method") == "POST"
                        and last_http.get("path") == "/step"
                        and all(
                            stats.get(http_key) == metrics.get(state_key)
                            for http_key, state_key in (
                                ("score", "final_score"),
                                ("max_score", "max_score"),
                                ("steps", "primitive_actions"),
                                ("max_dungeon_level", "max_depth"),
                            )
                        )
                    )
                )
            )
            sealed_local_server_loss_clean_exit = (
                not (attempt / "result.json").exists()
                and events[-1].get("type") == "turn.completed"
                and _is_failed_read_only_stats_command(last_command)
                and state.get("phase") == "running"
                and state.get("outcome") is None
                and metrics.get("died") is False
                and metrics.get("ascended") is False
                and metrics.get("escaped") is False
                and last_http_is_nonterminal
            )
        sealed_local_nle_segfault = False
        if row.get("local_nle_segfault_retry") is True:
            state = json.loads((attempt / "state.json").read_text(encoding="utf-8"))
            http_rows = [
                json.loads(line)
                for line in (attempt / "nh_http_trace.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.strip()
            ]
            last_http = http_rows[-1] if http_rows else {}
            response = last_http.get("response") or {}
            stats = response.get("stats") or {}
            metrics = state.get("metrics") or {}
            systemd_failure = row.get("systemd_failure") or {}
            dispatch = json.loads(
                (attempt / "dispatch.json").read_text(encoding="utf-8")
            )
            sealed_local_nle_segfault = (
                not (attempt / "result.json").exists()
                and row.get("processes_quiescent") is True
                and state.get("phase") == "running"
                and state.get("outcome") is None
                and metrics.get("died") is False
                and metrics.get("ascended") is False
                and metrics.get("escaped") is False
                and last_http.get("status") == 200
                and stats.get("game_over") is False
                and stats.get("steps") == metrics.get("primitive_actions")
                and stats.get("max_score") == metrics.get("max_score")
                and stats.get("max_dungeon_level") == metrics.get("max_depth")
                and systemd_failure == {
                    "unit": dispatch.get("unit"),
                    "result": "core-dump",
                    "exec_main_code": 3,
                    "exec_main_status": 11,
                }
            )
        sealed_local_thread_store_lock = False
        if row.get("local_thread_store_lock_retry") is True:
            result_path = attempt / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            seal = result.get("workspace_seal") or {}
            invocations = [
                json.loads(line)
                for line in (attempt / "agent_invocations.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.strip()
            ]
            last_invocation = invocations[-1]
            stderr = (attempt / "agent_stderr.log").read_text(
                encoding="utf-8", errors="replace",
            )
            expected_database = (
                attempt / "runtime" / "codex_home" / "thread_history_1.sqlite"
            ).as_posix()
            sealed_local_thread_store_lock = (
                row.get("result_sha256") == _sha256(result_path)
                and result.get("termination") == "native_agent_process_failure"
                and seal.get("remaining_descendants") == []
                and seal.get("manifest_quiesced") is True
                and last_invocation.get("record_type") == "complete"
                and int(last_invocation.get("return_code", 0)) == 1
                and int(last_invocation.get("action_delta", -1)) == 0
                and f"failed to open thread history DB at {expected_database}" in stderr
                and "database is locked (code -32603)" in stderr
            )
        sealed_local_agent_scope_launch = False
        if row.get("local_agent_scope_launch_retry") is True:
            result_path = attempt / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            seal = result.get("workspace_seal") or {}
            invocations = [
                json.loads(line)
                for line in (attempt / "agent_invocations.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.strip()
            ]
            last_invocation = invocations[-1]
            stderr_lines = [
                line.strip()
                for line in (attempt / "agent_stderr.log").read_text(
                    encoding="utf-8", errors="replace",
                ).splitlines()
                if line.strip()
            ]
            final_stderr = stderr_lines[-1] if stderr_lines else ""
            invocation_number = int(last_invocation.get("invocation", 0))
            provider_starts = sum(
                event.get("type") == "thread.started" for event in events
            )
            sealed_local_agent_scope_launch = (
                row.get("result_sha256") == _sha256(result_path)
                and result.get("termination") == "native_agent_process_failure"
                and seal.get("remaining_descendants") == []
                and seal.get("manifest_quiesced") is True
                and last_invocation.get("record_type") == "complete"
                and int(last_invocation.get("return_code", 0)) == 1
                and int(last_invocation.get("action_delta", -1)) == 0
                and invocation_number >= 1
                and provider_starts == invocation_number - 1
                and terminal.get("type") == "turn.completed"
                and final_stderr in {
                    "Failed to connect to user scope bus via local transport: Connection refused",
                    "Failed to start transient scope unit: Transport endpoint is not connected",
                }
            )
        sealed_claude_rate_limit_then_scope_launch = False
        if row.get("claude_rate_limit_then_scope_launch_retry") is True:
            result_path = attempt / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            seal = result.get("workspace_seal") or {}
            invocations = [
                json.loads(line)
                for line in (attempt / "agent_invocations.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.strip()
            ]
            complete_invocations = [
                invocation for invocation in invocations
                if invocation.get("record_type") == "complete"
            ]
            last_invocation = complete_invocations[-1]
            prior_invocation = complete_invocations[-2]
            stderr_lines = [
                line.strip()
                for line in (attempt / "agent_stderr.log").read_text(
                    encoding="utf-8", errors="replace",
                ).splitlines()
                if line.strip()
            ]
            final_stderr = stderr_lines[-1] if stderr_lines else ""
            terminal_result = str(terminal.get("result") or "")
            usage = terminal.get("usage") or {}
            sealed_claude_rate_limit_then_scope_launch = (
                row.get("result_sha256") == _sha256(result_path)
                and result.get("termination") == "native_agent_process_failure"
                and seal.get("remaining_descendants") == []
                and seal.get("manifest_quiesced") is True
                and len(complete_invocations) >= 2
                and int(last_invocation.get("invocation", 0))
                == int(prior_invocation.get("invocation", -1)) + 1
                and int(last_invocation.get("return_code", 0)) == 1
                and int(last_invocation.get("action_delta", -1)) == 0
                and int(prior_invocation.get("return_code", 0)) == 1
                and int(prior_invocation.get("action_delta", 0)) > 0
                and terminal.get("type") == "result"
                and terminal.get("subtype") == "success"
                and terminal.get("is_error") is True
                and terminal_result.startswith(
                    "API Error: Request rejected (429) \u00b7 rate limit exceeded "
                )
                and int(usage.get("output_tokens", 0)) > 0
                and final_stderr in {
                    "Failed to connect to user scope bus via local transport: Connection refused",
                    "Failed to start transient scope unit: Transport endpoint is not connected",
                }
            )
        sealed_provider_argument_limit = False
        if row.get("provider_argument_limit_retry") is True:
            result_path = attempt / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            seal = result.get("workspace_seal") or {}
            invocations = [
                json.loads(line)
                for line in (attempt / "agent_invocations.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
                if line.strip()
            ]
            last_invocation = invocations[-1]
            failure = terminal.get("error") or {}
            failure_message = str(failure.get("message") or "")
            provider_errors = [
                str(event.get("message") or "")
                for event in events[-3:]
                if event.get("type") == "error"
            ]
            exact_rejection = any(
                '"type": "invalid_request_error"' in message
                and '"code": "string_above_max_length"' in message
                and re.search(
                    r'"param": "input\[[0-9]+\]\.arguments"', message,
                ) is not None
                for message in [failure_message, *provider_errors]
            )
            sealed_provider_argument_limit = (
                row.get("result_sha256") == _sha256(result_path)
                and result.get("termination") == "native_agent_process_failure"
                and seal.get("remaining_descendants") == []
                and seal.get("manifest_quiesced") is True
                and last_invocation.get("record_type") == "complete"
                and int(last_invocation.get("return_code", 0)) == 1
                and terminal.get("type") == "turn.failed"
                and exact_rejection
            )
        sealed_synchronized_local_sigterm = False
        if row.get("synchronized_local_sigterm_retry") is True:
            sealed_synchronized_local_sigterm = (
                _is_attested_synchronized_local_sigterm(
                    attempt,
                    row,
                    expected_seed_sha256=expected_seed_sha256,
                )
            )
        if not (
            successful_provider_return
            or sealed_local_inactivity
            or sealed_pre_game_inactivity
            or sealed_local_server_loss
            or sealed_local_server_loss_clean_exit
            or sealed_local_nle_segfault
            or sealed_local_thread_store_lock
            or sealed_local_agent_scope_launch
            or sealed_claude_rate_limit_then_scope_launch
            or sealed_provider_argument_limit
            or sealed_synchronized_local_sigterm
        ):
            return None
        successor = str(row.get("authorized_successor_attempt_id") or "")
        if not (
            successor.startswith("attempt_")
            and len(successor) == 11
            and successor.removeprefix("attempt_").isdigit()
        ):
            return None
    except (IndexError, KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
        return None
    return {
        **row,
        "authorization_path": str(path),
        "authorization_sha256": _sha256(path),
    }


def _validate_bound_attempt_artifacts(path: Path, checks: dict[str, Any]) -> None:
    artifact_manifest_path = path / "artifact_manifest.json"
    if _sha256(artifact_manifest_path) != checks.get("artifact_manifest_sha256"):
        raise RuntimeError(f"selected artifact manifest changed: {path}")
    artifacts = json.loads(artifact_manifest_path.read_text(encoding="utf-8"))
    if not isinstance(artifacts, dict):
        raise RuntimeError(f"selected artifact manifest is invalid: {path}")
    actual_top_level = {
        item.name for item in path.iterdir()
        if item.is_file() and item.name != "artifact_manifest.json"
    }
    if set(artifacts) != actual_top_level:
        raise RuntimeError(f"selected artifact manifest coverage changed: {path}")
    for name, expected in artifacts.items():
        artifact = path / name
        if not artifact.is_file() or artifact.is_symlink() or _sha256(artifact) != expected:
            raise RuntimeError(f"selected artifact changed: {artifact}")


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


def games_directory(model_root: Path, checkpoint: int) -> Path:
    return model_root / "epochs" / f"epoch_{checkpoint:03d}" / "games"


def slot_directory(model_root: Path, checkpoint: int, repetition: int) -> Path:
    return games_directory(model_root, checkpoint) / f"train_{repetition}"


def control_directory(model_root: Path, checkpoint: int, repetition: int) -> Path:
    return games_directory(model_root, checkpoint) / ".slots" / f"train_{repetition}"


def discover_attempts(
    model_root: Path, checkpoint: int, repetition: int,
) -> list[tuple[str, Path]]:
    slot = slot_directory(model_root, checkpoint, repetition)
    result: list[tuple[str, Path]] = []
    if (slot / "result.json").is_file():
        result.append(("legacy_000", slot))
    attempts = slot / "attempts"
    if slot.is_dir() and not attempts.exists() and not result:
        result.append(("legacy_000", slot))
    if attempts.is_dir():
        for path in sorted(attempts.glob("attempt_[0-9][0-9][0-9]")):
            if path.is_dir() and not path.is_symlink():
                result.append((path.name, path))
    return result


def reserve_attempt(
    *,
    campaign: Path,
    model_tag: str,
    checkpoint: int,
    repetition: int,
    batch: str,
    retry_disposition_path: Path | None = None,
    retry_disposition_sha256: str | None = None,
    retry_of_attempt: str | None = None,
    retry_seed_sha256: str | None = None,
) -> dict[str, Any]:
    model_root = campaign / model_tag
    slot = slot_directory(model_root, checkpoint, repetition)
    attempts = slot / "attempts"
    control = control_directory(model_root, checkpoint, repetition)
    control.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = control / "dispatch.lock"
    with lock_path.open("a+") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        attempts.mkdir(parents=True, exist_ok=True, mode=0o700)
        existing = [
            int(path.name.removeprefix("attempt_"))
            for path in attempts.glob("attempt_[0-9][0-9][0-9]")
            if path.is_dir()
        ]
        ordinal = max(existing, default=0) + 1
        if ordinal > 999:
            raise RuntimeError(f"attempt ordinal exhausted: {slot}")
        attempt_id = f"attempt_{ordinal:03d}"
        retry_disposition: dict[str, Any] | None = None
        retry_fields = (
            retry_disposition_path,
            retry_disposition_sha256,
            retry_of_attempt,
            retry_seed_sha256,
        )
        if any(value is not None for value in retry_fields):
            if not all(value is not None for value in retry_fields):
                raise RuntimeError("incomplete retry disposition binding")
            prior = attempts / str(retry_of_attempt)
            retry_disposition = load_host_retry_disposition(
                prior, expected_seed_sha256=str(retry_seed_sha256),
            )
            if retry_disposition is None:
                raise RuntimeError("retry disposition is invalid")
            if retry_disposition["authorization_path"] != str(
                Path(str(retry_disposition_path)).resolve()
            ) or retry_disposition["authorization_sha256"] != retry_disposition_sha256:
                raise RuntimeError("retry disposition binding changed")
            if retry_disposition["authorized_successor_attempt_id"] != attempt_id:
                raise RuntimeError("retry disposition does not authorize this successor")
        output = attempts / attempt_id
        output.mkdir(mode=0o700)
        config = json.loads((campaign / "campaign.json").read_text(encoding="utf-8"))
        prefix = str(config["unit_prefix"])
        unit = (
            f"{prefix}-{model_tag}-cp{checkpoint:02d}-r{repetition}-"
            f"a{ordinal:03d}-{batch}.service"
        )
        dispatch = {
            "schema_version": DISPATCH_SCHEMA,
            "campaign": str(campaign.resolve()),
            "model_tag": model_tag,
            "checkpoint": checkpoint,
            "repetition": repetition,
            "attempt_id": attempt_id,
            "attempt_ordinal": ordinal,
            "unit": unit,
            "batch": batch,
            "reserved_epoch_seconds": time.time(),
        }
        if retry_disposition is not None:
            dispatch["host_retry_disposition"] = retry_disposition
        _atomic_json(output / "dispatch.json", dispatch)
        _atomic_json(control / f"dispatch_{attempt_id}.json", dispatch)
    return {**dispatch, "output": str(output)}


def selected_attempt_path(
    model_root: Path, checkpoint: int, repetition: int,
) -> Path | None:
    receipt_path = control_directory(
        model_root, checkpoint, repetition,
    ) / "selected_attempt.json"
    if not receipt_path.is_file():
        return None
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    if receipt.get("schema_version") != SELECTION_SCHEMA:
        raise RuntimeError(f"invalid selected attempt receipt: {receipt_path}")
    path = Path(str(receipt["attempt_path"])).resolve()
    if _sha256(path / "result.json") != receipt.get("result_sha256"):
        raise RuntimeError(f"selected result changed: {path}")
    verification_path = Path(str(receipt["verification_path"])).resolve()
    if _sha256(verification_path) != receipt.get("verification_sha256"):
        raise RuntimeError(f"selected verification changed: {verification_path}")
    verification = json.loads(verification_path.read_text(encoding="utf-8"))
    if verification.get("eligible") is not True:
        raise RuntimeError(f"selected verification is ineligible: {verification_path}")
    checks = verification.get("checks", {})
    _validate_bound_attempt_artifacts(path, checks)
    expected_workspace = checks.get("final_workspace_manifest_sha256")
    if (
        not isinstance(expected_workspace, str)
        or _workspace_manifest_sha256(path / "workspace") != expected_workspace
    ):
        raise RuntimeError(f"selected workspace changed: {path}")
    return path


def publish_selection(
    *,
    campaign: Path,
    model_tag: str,
    checkpoint: int,
    repetition: int,
    attempt_id: str,
    attempt_path: Path,
    verification_path: Path,
) -> dict[str, Any]:
    verification = json.loads(verification_path.read_text(encoding="utf-8"))
    if verification.get("schema_version") != VERIFICATION_SCHEMA:
        raise RuntimeError("verification schema is not current")
    if verification.get("verification_policy_version") != VERIFICATION_POLICY_VERSION:
        raise RuntimeError("verification policy is not current")
    if verification.get("verifier_source_sha256") != expected_verifier_source_sha256():
        raise RuntimeError("verification source is not current")
    if verification.get("eligible") is not True:
        raise RuntimeError("cannot select an ineligible attempt")
    if Path(str(verification.get("attempt"))).resolve() != attempt_path.resolve():
        raise RuntimeError("verification attempt path does not match selection")
    if verification.get("result_sha256") != _sha256(attempt_path / "result.json"):
        raise RuntimeError("result changed after verification")
    checks = verification.get("checks", {})
    _validate_bound_attempt_artifacts(attempt_path, checks)
    if _workspace_manifest_sha256(attempt_path / "workspace") != checks.get(
        "final_workspace_manifest_sha256"
    ):
        raise RuntimeError("workspace changed after verification")
    control = control_directory(campaign / model_tag, checkpoint, repetition)
    selection = control / "selected_attempt.json"
    receipt = {
        "schema_version": SELECTION_SCHEMA,
        "campaign": str(campaign.resolve()),
        "model_tag": model_tag,
        "checkpoint": checkpoint,
        "repetition": repetition,
        "attempt_id": attempt_id,
        "attempt_path": str(attempt_path.resolve()),
        "result_sha256": _sha256(attempt_path / "result.json"),
        "verification_path": str(verification_path.resolve()),
        "verification_sha256": _sha256(verification_path),
        "selected_epoch_seconds": time.time(),
    }
    if selection.is_file():
        existing = json.loads(selection.read_text(encoding="utf-8"))
        identity_fields = (
            "schema_version", "campaign", "model_tag", "checkpoint",
            "repetition", "attempt_id", "attempt_path", "result_sha256",
            "verification_path", "verification_sha256",
        )
        if any(existing.get(key) != receipt.get(key) for key in identity_fields):
            raise RuntimeError(f"logical slot already selected: {selection}")
        return existing
    _atomic_json(selection, receipt)
    return receipt


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    reserve = sub.add_parser("reserve")
    reserve.add_argument("--campaign", required=True)
    reserve.add_argument("--model-tag", required=True)
    reserve.add_argument("--checkpoint", type=int, required=True)
    reserve.add_argument("--repetition", type=int, required=True)
    reserve.add_argument("--batch", required=True)
    reserve.add_argument("--retry-disposition-path")
    reserve.add_argument("--retry-disposition-sha256")
    reserve.add_argument("--retry-of-attempt")
    reserve.add_argument("--retry-seed-sha256")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "reserve":
        value = reserve_attempt(
            campaign=Path(args.campaign).resolve(),
            model_tag=args.model_tag,
            checkpoint=args.checkpoint,
            repetition=args.repetition,
            batch=args.batch,
            retry_disposition_path=(
                Path(args.retry_disposition_path).resolve()
                if args.retry_disposition_path else None
            ),
            retry_disposition_sha256=args.retry_disposition_sha256,
            retry_of_attempt=args.retry_of_attempt,
            retry_seed_sha256=args.retry_seed_sha256,
        )
        print(json.dumps(value, sort_keys=True))
        return 0
    raise AssertionError(args.command)


if __name__ == "__main__":
    raise SystemExit(main())
