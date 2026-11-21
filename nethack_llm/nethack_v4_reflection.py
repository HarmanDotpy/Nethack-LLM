"""Single same-model reflection boundary for NetHack v4."""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import signal
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Sequence

from .runtime_utils import _prepare_runtime_trees
from .nethack_v3_protocol import (
    capabilities_guide,
    inventory_manifest,
    materialize_native_workspace,
    schema_guide,
    validate_candidate_review,
    validate_final_inventory,
)
from .nethack_v4_agent import (
    _agent_command,
    _atomic_json,
    _file_sha256,
    base_instructions,
    ISOLATED_WORKSPACE,
    _isolated_agent_command,
    _minimal_sandbox_root,
    _session_id,
    _tree_manifest,
)


REFLECTOR_INSTRUCTIONS_TEMPLATE = """Improve the persistent NetHack coding-agent inventory from real gameplay evidence.

Work only in this reflection workspace and the raw_path directories indexed by
feedback/games/game_index.json. Never inspect parent directories, sibling
campaigns, unlisted games, other lineages, unrelated host paths, credentials,
or session logs.

Edit only inventory and reflection_review.json. Preserve demonstrated behavior,
prefer reusable tools, native skills, strategy, and memory, and self-critique
before finalizing.

Root {instruction_file} and {native_skill_root}/ are read-only projections.
Write durable instructions to inventory/{instruction_file}, skills to
inventory/{native_skill_root}/<slug>/SKILL.md, and Python modules to
inventory/tools/. Runtime tools must use nethack_workspace. Obey every rule in
feedback/protocol/CAPABILITIES.md.
"""

REFLECTION_REVIEW_SCHEMA = {
    "proposal": "Focused evidence-backed proposal.",
    "evidence_trajectory_ids": ["checkpoint_000_train_valkyrie_r0"],
    "changes": [
        {"paths": ["strategy/main.md"], "intent": "Address observed failures."}
    ],
    "critique": "Regression and conflict review of the proposal.",
    "final_decision": "Final inventory decision after self-critique.",
    "validation_notes": "Tests and consistency checks performed before exit.",
}

DEFAULT_MAX_TOTAL_ATTEMPTS = 7

_AGENT_SCOPE_UNIT = re.compile(r"run-p[0-9]+-i[0-9]+[.]scope")


def _copy_tree(source: Path, destination: Path) -> None:
    if source.is_symlink() or not source.is_dir() or destination.exists():
        raise RuntimeError(f"unsafe reflection tree copy: {source} -> {destination}")
    shutil.copytree(source, destination, symlinks=False)


def _detached_attempt_agents(
    workspace: Path, *, proc_root: Path = Path("/proc"), uid: int | None = None,
) -> list[tuple[int, str | None]]:
    """Find agent processes whose command line is bound to one attempt workspace."""

    expected_uid = os.getuid() if uid is None else uid
    workspace_text = str(workspace.resolve())
    matches: list[tuple[int, str | None]] = []
    for process_dir in proc_root.iterdir():
        if not process_dir.name.isdigit():
            continue
        try:
            if process_dir.stat().st_uid != expected_uid:
                continue
            argv = [
                value.decode("utf-8", errors="replace")
                for value in (process_dir / "cmdline").read_bytes().split(b"\0")
                if value
            ]
            if not argv or Path(argv[0]).name not in {"claude", "codex"}:
                continue
            if not any(workspace_text in value for value in argv[1:]):
                continue
            scope = None
            for line in (process_dir / "cgroup").read_text(
                encoding="utf-8", errors="replace",
            ).splitlines():
                candidate = Path(line.partition("::")[2]).name
                if _AGENT_SCOPE_UNIT.fullmatch(candidate):
                    scope = candidate
                    break
            matches.append((int(process_dir.name), scope))
        except (FileNotFoundError, OSError, PermissionError, ValueError):
            continue
    return sorted(matches)


def _stop_detached_attempt_agents(workspace: Path) -> dict[str, Any]:
    """Stop only detached agent scopes tied to the timed-out attempt workspace."""

    matches = _detached_attempt_agents(workspace)
    units = sorted({unit for _pid, unit in matches if unit is not None})
    stopped_units: list[dict[str, Any]] = []
    for unit in units:
        try:
            result = subprocess.run(
                ["systemctl", "--user", "stop", unit],
                text=True, capture_output=True, timeout=30,
            )
            stopped_units.append({
                "unit": unit,
                "return_code": result.returncode,
                "stderr": result.stderr.strip()[-1000:],
            })
        except Exception as exc:
            stopped_units.append({
                "unit": unit,
                "error": f"{type(exc).__name__}: {exc}",
            })

    deadline = time.monotonic() + 5
    remaining = [pid for pid, _unit in matches if Path(f"/proc/{pid}").exists()]
    while remaining and time.monotonic() < deadline:
        time.sleep(0.1)
        remaining = [pid for pid in remaining if Path(f"/proc/{pid}").exists()]
    signaled: list[int] = []
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGTERM)
            signaled.append(pid)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 5
    remaining = [pid for pid in remaining if Path(f"/proc/{pid}").exists()]
    while remaining and time.monotonic() < deadline:
        time.sleep(0.1)
        remaining = [pid for pid in remaining if Path(f"/proc/{pid}").exists()]
    killed: list[int] = []
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 2
    while remaining and time.monotonic() < deadline:
        time.sleep(0.05)
        remaining = [pid for pid in remaining if Path(f"/proc/{pid}").exists()]
    return {
        "schema_version": "nethack-v4-detached-agent-cleanup.v1",
        "workspace": str(workspace.resolve()),
        "matched_processes": [
            {"pid": pid, "scope": unit} for pid, unit in matches
        ],
        "stopped_units": stopped_units,
        "signaled_pids": signaled,
        "killed_pids": killed,
        "remaining_pids": remaining,
    }


def _native_prompt_values(transport: str) -> tuple[str, str]:
    if transport == "codex":
        return "AGENTS.md", ".agents/skills"
    if transport == "claude":
        return "CLAUDE.md", ".claude/skills"
    raise ValueError("transport must be codex or claude")


def reflector_instructions(transport: str) -> str:
    instruction_file, native_skill_root = _native_prompt_values(transport)
    return REFLECTOR_INSTRUCTIONS_TEMPLATE.format(
        instruction_file=instruction_file,
        native_skill_root=native_skill_root,
    )


def _prompt(workspace: Path, transport: str = "codex") -> str:
    instruction_file, native_skill_root = _native_prompt_values(transport)
    return f"""Improve the persistent NetHack solver using the ten gameplay trajectories indexed under {workspace}/feedback/games.

The writable inventory, initialized from the latest accepted checkpoint, is at {workspace}/inventory. Every earlier accepted inventory and its raw-score history is under {workspace}/feedback/registry_history. The separate advisory score-best record is at {workspace}/feedback/score_best.json; scores across fresh seed sets are not directly comparable, so use it as evidence rather than as an automatic rollback target. Raw actor directories, complete native-agent event streams, every nh.sh request/response, every primitive action, final workspaces, and compact summaries are listed in {workspace}/feedback/games/game_index.json. Inspect any raw trajectory needed to support your conclusions.

This reflection has a hard 90-minute wall-clock limit. Finish broad evidence
exploration within 60 minutes and reserve the final 30 minutes for focused
inventory edits, reciprocal registry updates, `reflection_review.json`, the
protocol validator, and the full inventory test suite. A smaller complete and
validated change is preferable to unfinished broader work.

Restrict filesystem access to {workspace} and the exact raw_path directories in game_index.json. Do not inspect their parents, sibling runs, other lineages, or any unlisted host path.

Keep every shell operation inside the supplied reflection workspace. Do not
write under host `/tmp`, do not use `rm -rf`, and do not invoke or search for
prohibited host/network/process capabilities from Bash. Use the native Grep
tool for source-text searches. The host removes transient Python caches after
validation, so do not delete them yourself. If temporary analysis code is
useful, keep it under {workspace}/analysis or {workspace}/scratch. Those two
directories are audited but never published into an actor inventory. Do not
modify the supplied feedback, protocol, or registry-history files.

The inventory schema is {workspace}/feedback/protocol/SCHEMA.md. The executable-artifact and workspace capability contract is {workspace}/feedback/protocol/CAPABILITIES.md. Read both before editing.

Registry checklist: every non-meta inventory file, including instructions,
tests, references, package initializers, and skill resources, must have exactly
one active artifact owner. Every active artifact must link at least one failure;
failure/artifact links must be reciprocal; active failures must cite only IDs in
feedback/protocol/allowed_trajectory_ids.json. Only callable Python functions
use `owned/path.py:function_name` entrypoints. Commands, modules, Markdown,
tests, and `SKILL.md` files have no entrypoint.

You may create or modify inventory/{instruction_file}, native skills under inventory/{native_skill_root}/<slug>/SKILL.md, skill scripts, references, assets and tests, shared Python modules under inventory/tools/, strategies, memory templates, tests, and references. Prefer reusable deterministic infrastructure over generic advice.

Native skills may reference shared tools with normal imports such as `from tools.danger import assess_danger`, or invoke them with `python3 -m tools.danger`. Persisted Python tools may use ordinary deterministic Python documented in CAPABILITIES.md. For runtime file access and NetHack commands they must use `from nethack_workspace import read_text, write_text, append_text, run_nh`.

Do not add network access, NLE or emulator access, hidden-state access, dynamic runtime code or imports, unrestricted file access, arbitrary subprocesses, process control, agent hooks, plugins, MCP configuration, settings files, commands directories, dynamic skill shell directives, or access to anything outside the supplied workspace and indexed evidence.

Read {workspace}/feedback/protocol/SCHEMA.md. Directly reconcile and write inventory/meta/failures.json and inventory/meta/artifacts.json so they describe the resulting inventory and link changes to concrete trajectories.

Write {workspace}/reflection_review.json with proposal, evidence_trajectory_ids, changes, critique, final_decision, and validation_notes. First formulate a proposal, then critique it for unsupported conclusions, over-correction, regression risk, redundancy, contradictions, and loss of demonstrated capabilities. Revise the inventory and final decision after that critique.

The required `reflection_review.json` shape is:
{json.dumps(REFLECTION_REVIEW_SCHEMA, indent=2, sort_keys=True)}

Before finishing, run `python3 {workspace}/feedback/protocol/validate_final.py` and correct every reported path, registry, Python, or native-skill error until it passes. If inventory tests exist, run them with any test runner available in this workspace. The host will independently execute all inventory tests with pytest after this session. Ensure all files are syntactically complete and internally consistent.
"""


def _write_protocol_bundle(
    protocol: Path, *, workspace_view: Path, allowed_trajectory_ids: Sequence[str],
    transport: str,
) -> None:
    protocol.mkdir(parents=True, mode=0o700)
    (protocol / "SCHEMA.md").write_text(
        schema_guide(transport=transport), encoding="utf-8",
    )
    (protocol / "CAPABILITIES.md").write_text(
        capabilities_guide(transport=transport), encoding="utf-8",
    )
    shutil.copy2(Path(__file__).with_name("nethack_v3_protocol.py"), protocol)
    shutil.copy2(Path(__file__).with_name("nethack_workspace.py"), protocol)
    _atomic_json(protocol / "allowed_trajectory_ids.json", list(allowed_trajectory_ids))
    validator = protocol / "validate_final.py"
    validator.write_text(
        "from nethack_v3_protocol import main\n"
        "raise SystemExit(main(['validate-final', '--inventory', "
        f"{str(workspace_view / 'inventory')!r}, '--allowed-trajectories', "
        f"{str(workspace_view / 'feedback' / 'protocol' / 'allowed_trajectory_ids.json')!r}, "
        f"'--transport', {transport!r}]))\n",
        encoding="utf-8",
    )
    for path in protocol.iterdir():
        path.chmod(0o500 if path.suffix == ".py" else 0o400)
    protocol.chmod(0o500)


def _command(args: argparse.Namespace, workspace: Path, session_id: str | None) -> list[str]:
    shim = argparse.Namespace(
        transport=args.transport,
        agent_executable=args.agent_executable,
        model=args.model,
    )
    command = _agent_command(shim, workspace, session_id)
    if args.transport != "claude":
        return command
    try:
        permission_mode = command.index("--permission-mode")
    except ValueError:
        pass
    else:
        del command[permission_mode:permission_mode + 2]
    command[1:1] = [
        "--allow-dangerously-skip-permissions",
        "--dangerously-skip-permissions",
    ]
    return command


def _protected_workspace_manifest(workspace: Path) -> dict[str, str]:
    """Hash reflector-visible files that the prompt does not permit changing."""

    return {
        relative: digest
        for relative, digest in _tree_manifest(workspace).items()
        if not relative.startswith("inventory/")
        and not relative.startswith("analysis/")
        and not relative.startswith("scratch/")
        and relative != "reflection_review.json"
    }


def _normalized_tool_path(value: str, workspace: Path) -> str:
    if value.startswith("/"):
        return posixpath.normpath(value)
    return posixpath.normpath(f"{workspace.as_posix()}/{value}")


def _permission_audit(
    *, workspace: Path, event_log: Path, attempt: int,
    protected_before: dict[str, str], transport: str,
    filesystem_isolation: bool,
) -> dict[str, Any]:
    """Record and enforce the narrow write contract around permission bypass."""

    protected_after = _protected_workspace_manifest(workspace)
    protected_changes = sorted(
        relative
        for relative in set(protected_before) | set(protected_after)
        if protected_before.get(relative) != protected_after.get(relative)
    )
    tool_counts: Counter[str] = Counter()
    write_targets: list[str] = []
    unexpected_path_uses: list[dict[str, str]] = []
    audit_only_path_uses: list[dict[str, str]] = []
    bash_commands: list[str] = []
    suspicious_commands: list[str] = []
    audit_only_commands: list[str] = []
    permission_modes: list[str] = []
    permission_denials: list[Any] = []
    transient_write_targets: list[str] = []
    workspace_roots = (workspace.as_posix(), ISOLATED_WORKSPACE.as_posix())
    transient_roots = tuple(
        f"{root}/{name}"
        for root in workspace_roots
        for name in ("analysis", "scratch")
    )
    epoch_games_root = (workspace.parents[2] / "games").as_posix()
    evidence_root = "/home/harman/evidence"
    claude_tool_results_root = (
        workspace.parent / "runtime" / "claude_config" / "projects"
    ).as_posix()

    def is_claude_runtime_memory_path(path: str) -> bool:
        """Recognize Claude's attempt-local automatic compaction memory."""

        if not path.startswith(f"{claude_tool_results_root}/"):
            return False
        relative = path[len(claude_tool_results_root) + 1 :]
        parts = relative.split("/")
        return (
            len(parts) >= 3
            and bool(parts[0])
            and parts[1] == "memory"
            and parts[-1].endswith(".md")
        )
    command_risk = re.compile(
        r"(?:^|(?:&&|\|\||[;|]|\n)\s*)"
        r"(?:curl|wget|ssh|scp|nc|ncat|sudo|su|mount|umount|kill|pkill|systemctl)\b"
        r"|/(?:proc|sys|etc|root)(?:/|\b)"
        r"|/home/harman/(?:\.ssh|\.config|\.claude|\.codex)(?:/|\b)"
        r"|(?:^|[\s;&|])find\s+/(?:\s|$)"
    )
    audit_only_risk = re.compile(r"/tmp(?:/|\b|_)")
    if event_log.is_file():
        for raw in event_log.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            mode = row.get("permissionMode")
            if isinstance(mode, str):
                permission_modes.append(mode)
            denials = row.get("permission_denials")
            if isinstance(denials, list):
                permission_denials.extend(denials)
            message = row.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = str(block.get("name") or "unknown")
                tool_counts[name] += 1
                tool_input = block.get("input")
                if not isinstance(tool_input, dict):
                    continue
                if name in {"Write", "Edit"}:
                    raw_path = tool_input.get("file_path") or tool_input.get("path")
                    if isinstance(raw_path, str):
                        normalized = _normalized_tool_path(raw_path, workspace)
                        write_targets.append(normalized)
                        allowed_write = any(
                            normalized == f"{root}/reflection_review.json"
                            or normalized.startswith(f"{root}/inventory/")
                            for root in workspace_roots
                        )
                        transient_write = any(
                            normalized == root or normalized.startswith(f"{root}/")
                            for root in transient_roots
                        )
                        if transient_write:
                            transient_write_targets.append(normalized)
                        if is_claude_runtime_memory_path(normalized):
                            audit_only_path_uses.append({
                                "tool": name, "path": normalized,
                                "reason": "attempt-local Claude compaction memory",
                            })
                        elif not allowed_write and not transient_write:
                            unexpected_path_uses.append({
                                "tool": name, "path": normalized,
                            })
                elif name in {"Read", "Glob", "Grep"}:
                    raw_path = tool_input.get("file_path") or tool_input.get("path")
                    if isinstance(raw_path, str):
                        normalized = _normalized_tool_path(raw_path, workspace)
                        if not any(
                            normalized == root or normalized.startswith(f"{root}/")
                            for root in (
                                *workspace_roots, evidence_root, epoch_games_root,
                                claude_tool_results_root,
                            )
                        ):
                            unexpected_path_uses.append({
                                "tool": name, "path": normalized,
                            })
                elif name == "Bash":
                    shell_command = tool_input.get("command")
                    if isinstance(shell_command, str):
                        bash_commands.append(shell_command[:2048])
                        if command_risk.search(shell_command):
                            suspicious_commands.append(shell_command[:2048])
                        elif audit_only_risk.search(shell_command):
                            audit_only_commands.append(shell_command[:2048])
    violations: list[str] = []
    if protected_changes:
        violations.append("files outside inventory/ and reflection_review.json changed")
    if unexpected_path_uses:
        violations.append("tool requested a path outside the authorized evidence/workspace roots")
    if suspicious_commands:
        violations.append("shell command requested a prohibited host/network/process capability")
    return {
        "schema_version": "nethack-claude-reflection-permission-audit.v1",
        "attempt": attempt,
        "transport": transport,
        "dangerous_permission_bypass_enabled": transport == "claude",
        "filesystem_isolation_enabled": filesystem_isolation,
        "permission_modes": sorted(set(permission_modes)),
        "permission_denials": permission_denials,
        "tool_counts": dict(sorted(tool_counts.items())),
        "write_targets": sorted(set(write_targets)),
        "transient_write_targets": sorted(set(transient_write_targets)),
        "transient_workspace_files": sorted(
            relative
            for relative in _tree_manifest(workspace)
            if relative.startswith("analysis/")
            or relative.startswith("scratch/")
        ),
        "bash_commands": bash_commands,
        "audit_only_path_tool_uses": audit_only_path_uses,
        "unexpected_path_tool_uses": unexpected_path_uses,
        "suspicious_commands": suspicious_commands,
        "audit_only_commands": audit_only_commands,
        "protected_workspace_changes": protected_changes,
        "violations": violations,
    }


def _run_agent(
    args: argparse.Namespace,
    workspace: Path,
    runtime: Path,
    prompt: str,
    attempt: int,
    session_id: str | None,
    evidence_mounts: Sequence[tuple[Path, str]] = (),
) -> tuple[int, str | None]:
    isolated = bool(getattr(args, "filesystem_isolation", False))
    command = _command(
        args, ISOLATED_WORKSPACE if isolated else workspace, session_id,
    )
    if isolated:
        command = _isolated_agent_command(
            command, workspace=workspace, runtime=runtime,
            read_only_paths=evidence_mounts,
        )
    environment = {
        key: value for key, value in os.environ.items()
        if key in {
            "LANG", "LC_ALL", "LOGNAME", "PATH", "TMPDIR", "USER",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_DIR",
            "SSL_CERT_FILE", "THRIFT_TLS_CL_CERT_PATH", "THRIFT_TLS_CL_KEY_PATH",
            "http_proxy", "https_proxy", "no_proxy",
        }
    }
    environment.update({
        "HOME": str(runtime / "home"),
        "CODEX_HOME": str(runtime / "codex_home"),
        "CLAUDE_CONFIG_DIR": str(runtime / "claude_config"),
        "PATH": "/usr/local/bin/codex_cli:/usr/local/bin/claude_code/os:/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
        "NETHACK_WORKSPACE_ROOT": str(
            ISOLATED_WORKSPACE / "inventory" if isolated else workspace / "inventory"
        ),
        "PYTHONPATH": os.pathsep.join((
            str(
                ISOLATED_WORKSPACE / "feedback" / "protocol"
                if isolated else workspace / "feedback" / "protocol"
            ),
            str(ISOLATED_WORKSPACE / "inventory" if isolated else workspace / "inventory"),
        )),
    })
    stdout_path = workspace.parent / f"reflection_attempt_{attempt:02d}_events.jsonl"
    stderr_path = workspace.parent / f"reflection_attempt_{attempt:02d}_stderr.log"
    prompt_path = workspace.parent / f"reflection_attempt_{attempt:02d}_prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    protected_before = _protected_workspace_manifest(workspace)
    with stdout_path.open("x", encoding="utf-8") as stdout, stderr_path.open(
        "x", encoding="utf-8"
    ) as stderr:
        process = subprocess.Popen(
            command, cwd=("/" if isolated else workspace), env=environment,
            stdin=subprocess.PIPE,
            stdout=stdout, stderr=stderr, text=True, start_new_session=True,
        )
        assert process.stdin is not None
        process.stdin.write(prompt)
        process.stdin.close()
        timed_out = False
        try:
            return_code = process.wait(timeout=90 * 60)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(process.pid, 15)
            try:
                return_code = process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, 9)
                return_code = process.wait(timeout=30)
        if timed_out:
            _atomic_json(
                workspace.parent / f"detached_cleanup_attempt_{attempt:02d}.json",
                _stop_detached_attempt_agents(workspace),
            )
    # Pytest and imports may create caches at the reflection-workspace root.
    # They are deterministic tool byproducts, not reflector-authored changes.
    _remove_transient_python_caches(workspace)
    audit = _permission_audit(
        workspace=workspace, event_log=stdout_path, attempt=attempt,
        protected_before=protected_before, transport=args.transport,
        filesystem_isolation=isolated,
    )
    _atomic_json(
        workspace.parent / f"permission_audit_attempt_{attempt:02d}.json", audit,
    )
    return return_code, session_id or _session_id(stdout_path, args.transport)


def _remove_transient_python_caches(inventory: Path) -> None:
    """Remove interpreter/test caches from an inventory or workspace tree."""

    for name in ("__pycache__", ".pytest_cache"):
        for path in sorted(
            inventory.rglob(name), key=lambda item: len(item.parts), reverse=True
        ):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
    for suffix in ("*.pyc", "*.pyo"):
        for path in inventory.rglob(suffix):
            if path.is_file() and not path.is_symlink():
                path.unlink()


def _remove_validation_workspace(path: Path) -> None:
    """Remove host-owned validation copies even after files were made read-only."""

    if not path.exists() or path.is_symlink():
        return
    for item in path.rglob("*"):
        if not item.is_symlink():
            item.chmod(item.stat().st_mode | stat.S_IWUSR)
    path.chmod(path.stat().st_mode | stat.S_IWUSR)
    shutil.rmtree(path)


def _validate(
    workspace: Path,
    trajectory_ids: list[str],
    *,
    transport: str,
    attempt: int,
) -> tuple[bool, str]:
    errors: list[str] = []
    inventory = workspace / "inventory"
    audit_path = workspace.parent / f"permission_audit_attempt_{attempt:02d}.json"
    try:
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        violations = audit.get("violations")
        if not isinstance(violations, list):
            raise ValueError("permission audit violations field is invalid")
        if violations:
            errors.append("permission audit: " + "; ".join(map(str, violations)))
            suspicious = audit.get("suspicious_commands")
            if isinstance(suspicious, list) and suspicious:
                excerpts = [
                    f"  {index}. {str(command)[:500]}"
                    for index, command in enumerate(suspicious[:5], start=1)
                ]
                errors.append(
                    "permission audit offending command excerpts:\n"
                    + "\n".join(excerpts)
                )
    except Exception as exc:
        errors.append(f"permission audit unavailable: {type(exc).__name__}: {exc}")
    _remove_transient_python_caches(inventory)
    protocol_valid = False
    try:
        validate_final_inventory(
            inventory, allowed_trajectory_ids=trajectory_ids,
            transport=transport,
        )
        protocol_valid = True
    except Exception as exc:
        errors.append(f"protocol validation: {type(exc).__name__}: {exc}")
    try:
        review_path = workspace / "reflection_review.json"
        review = json.loads(review_path.read_text(encoding="utf-8"))
        required = set(REFLECTION_REVIEW_SCHEMA)
        if not isinstance(review, dict) or set(review) != required:
            raise ValueError(
                "reflection_review.json must contain exactly: "
                + ", ".join(sorted(required))
            )
        notes = review["validation_notes"]
        if not isinstance(notes, str) or not notes.strip() or len(notes) > 32768:
            raise ValueError("reflection_review.validation_notes must be a non-empty string")
        compatibility_path = workspace / ".reflection_review_v3_compat.json"
        _atomic_json(
            compatibility_path,
            {key: value for key, value in review.items() if key != "validation_notes"},
        )
        try:
            validate_candidate_review(
                compatibility_path,
                allowed_trajectory_ids=trajectory_ids,
            )
        finally:
            compatibility_path.unlink(missing_ok=True)
    except Exception as exc:
        errors.append(f"reflection review validation: {type(exc).__name__}: {exc}")
    tests = workspace / "inventory" / "tests"
    if protocol_valid and tests.is_dir() and any(tests.rglob("test_*.py")):
        test_workspace = workspace.parent / f".inventory-test-attempt-{attempt:02d}"
        try:
            if test_workspace.exists():
                _remove_validation_workspace(test_workspace)
            (test_workspace / "feedback").mkdir(parents=True, mode=0o700)
            _copy_tree(inventory, test_workspace / "inventory")
            _copy_tree(
                workspace / "feedback" / "protocol",
                test_workspace / "feedback" / "protocol",
            )
            test_command = _isolated_test_command(test_workspace)
            result = subprocess.run(
                test_command, cwd="/", text=True, capture_output=True,
                timeout=180,
            )
        except Exception as exc:
            errors.append(
                f"inventory test sandbox failed: {type(exc).__name__}: {exc}"
            )
            result = None
        stdout = result.stdout if result is not None else ""
        stderr = result.stderr if result is not None else ""
        (workspace.parent / f"inventory_tests_attempt_{attempt:02d}.stdout.log").write_text(
            stdout, encoding="utf-8"
        )
        (workspace.parent / f"inventory_tests_attempt_{attempt:02d}.stderr.log").write_text(
            stderr, encoding="utf-8"
        )
        if result is not None and result.returncode:
            errors.append(
                f"inventory tests exited {result.returncode}:\n{stdout}\n{stderr}"
            )
        _remove_validation_workspace(test_workspace)
    if protocol_valid:
        projection = workspace.parent / f".actor-projection-attempt-{attempt:02d}"
        try:
            if projection.exists():
                shutil.rmtree(projection)
            projection.mkdir(mode=0o700)
            materialize_native_workspace(
                inventory, projection, transport=transport,
                base_instructions=base_instructions(transport),
                project_inventory=True, direct_native_inventory=True,
            )
            shutil.copy2(
                Path(__file__).with_name("nethack_workspace.py"),
                projection / "nethack_workspace.py",
            )
            artifacts = json.loads(
                (inventory / "meta" / "artifacts.json").read_text(encoding="utf-8")
            )
            entrypoints = sorted(
                entrypoint
                for artifact in artifacts.get("artifacts", [])
                if artifact.get("status") == "active"
                for entrypoint in artifact.get("entrypoints", [])
            )
            if entrypoints:
                result = subprocess.run(
                    _isolated_entrypoint_command(projection, entrypoints),
                    cwd="/", text=True, capture_output=True, timeout=180,
                )
                (workspace.parent / f"entrypoint_smoke_attempt_{attempt:02d}.stdout.log").write_text(
                    result.stdout, encoding="utf-8"
                )
                (workspace.parent / f"entrypoint_smoke_attempt_{attempt:02d}.stderr.log").write_text(
                    result.stderr, encoding="utf-8"
                )
                if result.returncode:
                    errors.append(
                        "actor-projected entrypoint smoke test failed:\n"
                        + result.stdout + "\n" + result.stderr
                    )
        except Exception as exc:
            errors.append(
                f"actor projection validation failed: {type(exc).__name__}: {exc}"
            )
        finally:
            _remove_validation_workspace(projection)
    _remove_transient_python_caches(inventory)
    if protocol_valid and not errors:
        try:
            validate_final_inventory(
                inventory, allowed_trajectory_ids=trajectory_ids,
                transport=transport,
            )
        except Exception as exc:
            errors.append(f"post-test protocol validation: {type(exc).__name__}: {exc}")
    return not errors, "\n\n".join(errors)


def _snapshot_candidate(workspace: Path, attempt: int) -> None:
    inventory = workspace / "inventory"
    _remove_transient_python_caches(inventory)
    destination = workspace.parent / "candidate_snapshots" / f"attempt_{attempt:02d}"
    destination.parent.mkdir(mode=0o700, exist_ok=True)
    shutil.copytree(inventory, destination / "inventory", symlinks=True)
    review = workspace / "reflection_review.json"
    if review.is_file() and not review.is_symlink():
        shutil.copy2(review, destination / "reflection_review.json")
    try:
        manifest = inventory_manifest(inventory)
        _atomic_json(destination / "manifest.json", manifest)
    except Exception as exc:
        _atomic_json(destination / "manifest_error.json", {
            "error_type": type(exc).__name__, "error": str(exc),
        })


def _bubblewrap_executable() -> str | None:
    bubblewrap = shutil.which("bwrap")
    if bubblewrap:
        return bubblewrap
    roots = sorted(
        Path.home().glob(
            ".codex/packages/meta-dotslash/releases/*/codex-path/bwrap"
        ),
        key=lambda path: path.stat().st_mtime if path.is_file() else 0,
        reverse=True,
    )
    return str(roots[0]) if roots and os.access(roots[0], os.X_OK) else None


def _isolated_test_command(workspace: Path) -> list[str]:
    bubblewrap = _bubblewrap_executable()
    if not bubblewrap:
        raise RuntimeError("inventory tests require bubblewrap isolation")
    environment_root = Path(sys.executable).parent.parent
    isolated_environment = Path("/home/harman/test-venv")
    isolated_workspace = ISOLATED_WORKSPACE
    command = [
        bubblewrap, "--die-with-parent", "--new-session", "--unshare-net",
        "--unshare-pid", *_minimal_sandbox_root(), "--proc", "/proc",
        "--dev-bind", "/dev", "/dev", "--tmpfs", "/tmp",
    ]
    command.extend([
        "--dir", str(isolated_workspace),
        "--bind", str(workspace), str(isolated_workspace),
        "--dir", str(isolated_environment), "--ro-bind", str(environment_root),
        str(isolated_environment), "--setenv", "HOME", "/tmp",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--setenv", "NETHACK_WORKSPACE_ROOT",
        str(isolated_workspace / "inventory"), "--setenv", "PYTHONPATH",
        os.pathsep.join((
            str(isolated_workspace / "feedback" / "protocol"),
            str(isolated_workspace / "inventory"),
        )), "--chdir", str(isolated_workspace), "--",
        str(isolated_environment / "bin" / "python"), "-m", "pytest", "-q",
        str(isolated_workspace / "inventory" / "tests"),
    ])
    return command


def _isolated_entrypoint_command(
    workspace: Path, entrypoints: Sequence[str],
) -> list[str]:
    """Import every actor-projected entrypoint inside the networkless sandbox."""

    bubblewrap = _bubblewrap_executable()
    if not bubblewrap:
        raise RuntimeError("entrypoint checks require bubblewrap isolation")
    environment_root = Path(sys.executable).parent.parent
    isolated_environment = Path("/home/harman/test-venv")
    isolated_workspace = ISOLATED_WORKSPACE
    check = r'''import importlib, importlib.util, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
for entrypoint in json.loads(sys.argv[2]):
    relative, function_name = entrypoint.rsplit(":", 1)
    path = root / relative
    parts = pathlib.PurePosixPath(relative).with_suffix("").parts
    if all(part.isidentifier() for part in parts):
        module = importlib.import_module(".".join(parts))
    else:
        name = "_nethack_entrypoint_" + str(abs(hash(relative)))
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {relative}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    value = getattr(module, function_name, None)
    if not callable(value):
        raise RuntimeError(f"entrypoint is not callable: {entrypoint}")
'''
    return [
        bubblewrap, "--die-with-parent", "--new-session", "--unshare-net",
        "--unshare-pid", *_minimal_sandbox_root(), "--proc", "/proc",
        "--dev-bind", "/dev", "/dev", "--tmpfs", "/tmp",
        "--dir", str(isolated_workspace),
        "--bind", str(workspace), str(isolated_workspace),
        "--dir", str(isolated_environment), "--ro-bind", str(environment_root),
        str(isolated_environment), "--setenv", "HOME", "/tmp",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--setenv", "NETHACK_WORKSPACE_ROOT", str(isolated_workspace),
        "--setenv", "PYTHONPATH", str(isolated_workspace),
        "--chdir", str(isolated_workspace), "--",
        str(isolated_environment / "bin" / "python"), "-c", check,
        str(isolated_workspace), json.dumps(list(entrypoints)),
    ]


def _run(args: argparse.Namespace) -> int:
    output = Path(args.output_dir).absolute()
    latest_inventory = Path(args.champion_inventory).absolute()
    games = [Path(value).absolute() for value in args.game]
    filesystem_isolation = bool(getattr(args, "filesystem_isolation", False))
    max_total_attempts = int(getattr(
        args, "max_total_attempts", DEFAULT_MAX_TOTAL_ATTEMPTS,
    ))
    if max_total_attempts <= 0:
        raise ValueError("max_total_attempts must be positive")
    if output.exists() or output.is_symlink():
        raise RuntimeError(f"reflection output exists: {output}")
    if len(games) != 10 or any(not game.is_dir() for game in games):
        raise RuntimeError("reflection requires exactly ten durable game directories")
    output.mkdir(parents=True, mode=0o700)
    workspace = output / "workspace"
    workspace.mkdir(mode=0o700)
    validate_final_inventory(latest_inventory, transport=args.transport)
    input_inventory_manifest = inventory_manifest(latest_inventory)
    _copy_tree(latest_inventory, workspace / "inventory")
    materialize_native_workspace(
        workspace / "inventory", workspace, transport=args.transport,
        base_instructions=reflector_instructions(args.transport),
        direct_native_inventory=True,
    )
    summaries = workspace / "feedback" / "games"
    summaries.mkdir(parents=True, mode=0o700)
    trajectory_ids: list[str] = []
    game_rows: list[dict[str, Any]] = []
    evidence_mounts: list[tuple[Path, str]] = []
    for game in games:
        result = json.loads((game / "result.json").read_text(encoding="utf-8"))
        trajectory_id = str(result.get("episode_id") or (
            f"checkpoint_{args.checkpoint:03d}_train_valkyrie_"
            f"r{int(result['repetition'])}"
        ))
        trajectory_ids.append(trajectory_id)
        evidence_path = f"/home/harman/evidence/{trajectory_id}"
        evidence_mounts.append((game, evidence_path))
        row = {
            "trajectory_id": trajectory_id,
            "raw_path": evidence_path if filesystem_isolation else str(game),
            "result_sha256": _file_sha256(game / "result.json"),
            "metrics": result["metrics"],
            "termination": result["termination"],
        }
        game_rows.append(row)
        _atomic_json(summaries / f"{trajectory_id}.json", row)
    _atomic_json(summaries / "game_index.json", {"games": game_rows})
    cumulative_trajectory_ids = [
        f"checkpoint_{checkpoint:03d}_train_valkyrie_r{repetition}"
        for checkpoint in range(args.checkpoint + 1)
        for repetition in range(10)
    ]
    workspace_view = ISOLATED_WORKSPACE if filesystem_isolation else workspace
    _write_protocol_bundle(
        workspace / "feedback" / "protocol",
        workspace_view=workspace_view,
        allowed_trajectory_ids=cumulative_trajectory_ids,
        transport=args.transport,
    )
    history_target = workspace / "feedback" / "registry_history"
    history = Path(args.history).absolute()
    if history.is_dir():
        _copy_tree(history, history_target)
    else:
        history_target.mkdir(parents=True, mode=0o700)
    history_manifest = inventory_manifest(history_target)
    score_best_path = getattr(args, "score_best_record", None)
    score_best_sha256: str | None = None
    if score_best_path:
        source = Path(score_best_path).absolute()
        if source.is_file() and not source.is_symlink():
            value = json.loads(source.read_text(encoding="utf-8"))
            checkpoint_value = int(value["checkpoint"])
            value["inventory"] = (
                f"feedback/registry_history/checkpoint_{checkpoint_value:03d}/inventory"
            )
            target = workspace / "feedback" / "score_best.json"
            _atomic_json(target, value)
            score_best_sha256 = _file_sha256(source)
    runtime, _, _ = _prepare_runtime_trees(output, None)
    prompt = _prompt(workspace_view, args.transport)
    return_code, session_id = _run_agent(
        args, workspace, runtime, prompt, 1, None, evidence_mounts,
    )
    attempts = 1
    _snapshot_candidate(workspace, attempts)
    valid, errors = _validate(
        workspace, cumulative_trajectory_ids,
        transport=args.transport, attempt=attempts,
    )
    _atomic_json(output / f"validation_attempt_{attempts:02d}.json", {
        "attempt": attempts, "valid": valid, "errors": errors or None,
    })
    instruction_file, native_skill_root = _native_prompt_values(args.transport)
    max_repairs = max_total_attempts - 1
    for repair_number in range(1, max_total_attempts):
        if valid or not session_id or return_code != 0:
            break
        repair = f"""Host validation rejected the current proposed inventory. This is repair {repair_number} of {max_repairs}. Preserve valid evidence-backed work and correct the smallest necessary set of files.

The complete validation and test report is:

{errors}

This repair response also has a hard 90-minute wall-clock limit. Address the
reported failures first and reserve enough time to rerun protocol validation
and the complete inventory test suite.

Re-read feedback/protocol/SCHEMA.md, feedback/protocol/CAPABILITIES.md, reflection_review.json, inventory/meta/failures.json, and inventory/meta/artifacts.json.

Use only the native skill path inventory/{native_skill_root}/<slug>/SKILL.md and project instructions file inventory/{instruction_file}. Shared modules belong under inventory/tools/. Persisted runtime code must use nethack_workspace for file access and NetHack commands.

Keep every shell operation inside the supplied reflection workspace. Do not write under host `/tmp`, do not use `rm -rf`, and do not invoke or search for prohibited host/network/process capabilities from Bash. Use the native Grep tool for source-text searches. The host removes transient Python caches after validation, so do not delete them yourself.

Reconcile all artifact paths, entrypoints, ownership, trajectory evidence, and reciprocal failure/artifact links after repairing the code.

Run `python3 feedback/protocol/validate_final.py`. If inventory tests exist, run them with any available local test runner; the host will independently execute them with pytest. Do not finish until validation passes or you have exhausted this repair response.
"""
        attempts += 1
        return_code, resumed_session_id = _run_agent(
            args, workspace, runtime, repair, attempts, session_id,
            evidence_mounts,
        )
        if resumed_session_id:
            session_id = resumed_session_id
        _snapshot_candidate(workspace, attempts)
        valid, errors = _validate(
            workspace, cumulative_trajectory_ids,
            transport=args.transport, attempt=attempts,
        )
        _atomic_json(output / f"validation_attempt_{attempts:02d}.json", {
            "attempt": attempts, "valid": valid, "errors": errors or None,
        })
    if return_code != 0:
        _atomic_json(output / "FAILED.json", {
            "schema_version": "nethack-yippee-native-reflection-failure.v1",
            "checkpoint": args.checkpoint,
            "model": args.model,
            "transport": args.transport,
            "attempts": attempts,
            "return_code": return_code,
            "validation_errors": errors or None,
            "classification": "retryable_reflection_infrastructure_failure",
        })
        return 2
    published = output / "published_boundary"
    staging = output / f".published_boundary.stage-{os.getpid()}"
    staging.mkdir(mode=0o700)
    status = "accepted" if valid and return_code == 0 else "rolled_back"
    source = workspace / "inventory" if status == "accepted" else latest_inventory
    _copy_tree(source, staging / "final_inventory")
    execution_evidence = staging / "execution_evidence"
    execution_evidence.mkdir(mode=0o700)
    evidence_sources = [
        *sorted(output.glob("reflection_attempt_*_prompt.txt")),
        *sorted(output.glob("reflection_attempt_*_events.jsonl")),
        *sorted(output.glob("reflection_attempt_*_stderr.log")),
        *sorted(output.glob("permission_audit_attempt_*.json")),
        *sorted(output.glob("validation_attempt_*.json")),
    ]
    review_path = workspace / "reflection_review.json"
    if review_path.is_file():
        evidence_sources.append(review_path)
    for evidence_source in evidence_sources:
        shutil.copy2(evidence_source, execution_evidence / evidence_source.name)
    execution_manifest = inventory_manifest(execution_evidence)
    manifest = inventory_manifest(staging / "final_inventory")
    receipt = {
        "schema_version": "nethack-yippee-native-reflection.v6",
        "status": status,
        "campaign": str(Path(getattr(args, "campaign", output.parent)).absolute()),
        "model_tag": str(getattr(args, "model_tag", args.model)),
        "checkpoint": args.checkpoint,
        "target_checkpoint": args.checkpoint + 1,
        "model": args.model,
        "transport": args.transport,
        "runtime_source_commit": str(
            getattr(args, "source_commit", "unversioned-test-runtime")
        ),
        "trajectory_ids": sorted(trajectory_ids),
        "cumulative_trajectory_ids": cumulative_trajectory_ids,
        "attempts": attempts,
        "max_total_attempts": max_total_attempts,
        "return_code": return_code,
        "validation_errors": errors or None,
        "input_inventory": input_inventory_manifest,
        "input_inventory_sha256": hashlib.sha256(
            json.dumps(
                input_inventory_manifest, sort_keys=True, separators=(",", ":"),
            ).encode()
        ).hexdigest(),
        "history_manifest_sha256": hashlib.sha256(
            json.dumps(history_manifest, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "score_best_sha256": score_best_sha256,
        "game_evidence": [
            {
                "trajectory_id": row["trajectory_id"],
                "result_sha256": row["result_sha256"],
                "artifact_manifest_sha256": (
                    _file_sha256(game / "artifact_manifest.json")
                    if (game / "artifact_manifest.json").is_file() else None
                ),
            }
            for row, game in zip(game_rows, games)
        ],
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "protocol_manifest_sha256": hashlib.sha256(
            json.dumps(
                inventory_manifest(workspace / "feedback" / "protocol"),
                sort_keys=True, separators=(",", ":"),
            ).encode()
        ).hexdigest(),
        "reflection_review_sha256": (
            _file_sha256(workspace / "reflection_review.json")
            if (workspace / "reflection_review.json").is_file() else None
        ),
        "validation_receipts": {
            path.name: _file_sha256(path)
            for path in sorted(output.glob("validation_attempt_*.json"))
        },
        "execution_evidence": execution_manifest,
        "execution_evidence_sha256": hashlib.sha256(
            json.dumps(
                execution_manifest, sort_keys=True, separators=(",", ":"),
            ).encode()
        ).hexdigest(),
        "inventory": manifest,
        "inventory_sha256": hashlib.sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    }
    _atomic_json(staging / "reflection_receipt.json", receipt)
    _atomic_json(staging / "COMPLETED.json", {
        "status": status,
        "reflection_receipt_sha256": _file_sha256(
            staging / "reflection_receipt.json"
        ),
    })
    os.replace(staging, published)
    descriptor = os.open(output, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--champion-inventory", required=True)
    parser.add_argument("--history", required=True)
    parser.add_argument("--game", action="append", required=True)
    parser.add_argument("--checkpoint", type=int, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--transport", choices=("codex", "claude"), required=True)
    parser.add_argument("--agent-executable", required=True)
    parser.add_argument("--campaign")
    parser.add_argument("--model-tag")
    parser.add_argument("--source-commit")
    parser.add_argument("--score-best-record")
    parser.add_argument("--filesystem-isolation", action="store_true")
    parser.add_argument(
        "--max-total-attempts", type=int,
        default=DEFAULT_MAX_TOTAL_ATTEMPTS,
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    return _run(_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
