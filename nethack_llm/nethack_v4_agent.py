"""Yippee-style native coding-agent runner for one durable NetHack game."""

from __future__ import annotations

import argparse
import ast
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import shutil
import subprocess
import threading
import time
from typing import Any, Sequence

from .nethack_v4_challenge import ChallengeNetHackController
from .nethack_v3_protocol import (
    capabilities_guide,
    initialize_registries,
    materialize_native_workspace,
    validate_final_inventory,
)
from .nethack_v4_verifier import is_checkpoint_eligible_termination


SCHEMA = "nethack-yippee-native-agent.v4"
ISOLATED_WORKSPACE = Path("/home/harman/workspace")
ISOLATED_RUNTIME = Path("/home/harman/runtime")
SOLVER_PROMPT_TEMPLATE = """Play NetHack. Read INTERFACE.md, GAME.md, CAPABILITIES.md, memory/main.md, and
the installed project instructions and native skills.

Start with ./nh.sh reset to begin one game. Your goal is to win: descend to
retrieve the Amulet of Yendor, then ascend. Do not stop voluntarily while the
game remains active.

Only call reset once. Calling reset again forfeits the game.

Use installed strategies, memory, skills, and shared tools when relevant. You
may create temporary episode-local tools and notes. For Python file access or
programmatic NetHack interaction, use the host-owned nethack_workspace API
documented in CAPABILITIES.md.

Inspect and modify only this game workspace. The only game interface is ./nh.sh
or nethack_workspace.run_nh().
"""
CONTINUATION_PROMPT = """The same NetHack game is still active. Prior actions are already durable.

Read memory/main.md, run ./nh.sh stats, inspect the current public state, and
continue playing from that state. Use the installed project instructions,
native skills, strategies, and shared tools when relevant.

Do not reset, repeat already completed actions, inspect anything outside this
workspace, or stop voluntarily while the game remains active.
"""
BASE_INSTRUCTIONS_TEMPLATE = """You are the persistent solver for one NetHack game.

Use ./nh.sh for the real environment; never simulate it. Before acting, read
GAME.md, INTERFACE.md, CAPABILITIES.md, memory/main.md, and {instruction_file}.
Load relevant native skills from {native_skill_root} and shared modules from
tools/.

Persisted Python tools must use `from nethack_workspace import read_text,
write_text, append_text, run_nh` instead of direct filesystem I/O or subprocesses.
You may invoke ./nh.sh directly. Episode-local tools, maps, skills, strategies,
and memory are allowed; keep compactable state in memory/main.md. Only
reflection promotes changes to later games.

Inspect and modify only this game workspace. Do not inspect parent directories,
sibling runs, other campaigns, unrelated host paths, credentials, session logs,
NLE internals, hidden state, or network services. Do not modify nh.sh, runtime
controls, scoring, tracing, or host-provided modules.
"""


def _native_prompt_values(transport: str) -> tuple[str, str]:
    if transport == "codex":
        return "AGENTS.md", ".agents/skills"
    if transport == "claude":
        return "CLAUDE.md", ".claude/skills"
    raise ValueError("transport must be codex or claude")


def solver_prompt(transport: str) -> str:
    _native_prompt_values(transport)
    return SOLVER_PROMPT_TEMPLATE


def base_instructions(transport: str) -> str:
    instruction_file, native_skill_root = _native_prompt_values(transport)
    return BASE_INSTRUCTIONS_TEMPLATE.format(
        instruction_file=instruction_file,
        native_skill_root=native_skill_root,
    )


# Compatibility aliases for prompt-inspection callers.
SOLVER_PROMPT = solver_prompt("codex")
BASE_INSTRUCTIONS = base_instructions("codex")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("x", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _append_jsonl(path: Path, value: Any) -> None:
    with path.open("a", encoding="utf-8") as handle:
        os.chmod(path, 0o600)
        handle.write(_canonical(value) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _prepare_runtime_trees(output: Path) -> Path:
    runtime = output / "runtime"
    runtime.mkdir(mode=0o700)
    for name in ("home", "codex_home", "claude_config"):
        (runtime / name).mkdir(mode=0o700)
    return runtime


def _extract_yippee_game_doc(path: Path, actions: str) -> str:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if not isinstance(call.func, ast.Name) or call.func.id != "_register":
            continue
        if len(call.args) != 2:
            continue
        if ast.literal_eval(call.args[0]) == "nethack_wiki":
            prompt = ast.literal_eval(call.args[1]).format(actions=actions)
            prompt = prompt.replace("\nRESPONSE_INSTRUCTIONS", "").replace(
                "RESPONSE_INSTRUCTIONS", ""
            )
            replacements = {
                "You are playing val-hum-neu-fem.":
                    "You are playing val-dwa-law-fem (lawful dwarf Valkyrie).",
                "Neutral Valkyries benefit from wishing for artifact items unavailable to lawful characters.":
                    "Apply lawful-alignment artifact and sacrifice restrictions.",
                '* The "?" character is NOT available. When the game shows "[d or ?*]", you must pick an item letter directly (e.g. "d") or use "*" to see all items. Do NOT send "?".':
                    '* The "?" and "*" printable responses are available for item prompts.',
                '* Extended commands prefixed with "#" are NOT supported (e.g. "#quit", "#pray"). Use the named action instead (e.g. "pray", "quit").':
                    '* Printable "#" is available, but named actions such as "pray" and "quit" are usually simpler.',
                '* When the message ends with --More--, you MUST respond with "more" to dismiss it before any other command will work. --More-- appears when the game has more text to display, commonly during combat (multiple hits), when descending/ascending stairs, and when several events happen at once.':
                    '* The interface automatically dismisses --More-- prompts and counts those primitive actions; do not send a separate "more" command.',
            }
            for stale, corrected in replacements.items():
                prompt = prompt.replace(stale, corrected)
            forbidden = (
                "You are playing val-hum-neu-fem.",
                'The "?" character is NOT available',
                "you MUST respond with \"more\"",
            )
            if any(value in prompt for value in forbidden):
                raise RuntimeError("generated GAME.md retains stale interface guidance")
            return prompt
    raise RuntimeError(f"nethack_wiki prompt is absent from {path}")


def _interface_doc(actions: list[dict[str, Any]]) -> str:
    action_text = "\n".join(
        f"- `{row['action']}`: {row['description']}" for row in actions
    )
    return f"""# NetHack Interface

A game server is running. Interact with it only through `./nh.sh`.

```bash
./nh.sh reset       # start the sole game attempt
./nh.sh <action>    # take one game action
./nh.sh stats       # read current public statistics without advancing
```

Each action is a single command. Send an action and its direction or item
selection separately. `--More--` prompts are dismissed automatically. Every
printable ASCII character is accepted, including item letters, menu responses,
`*`, `>`, `<`, and text-entry characters.

## Available Actions

{action_text}
"""


def _write_nh_script(workspace: Path, port: int, token: str) -> None:
    script = workspace / "nh.sh"
    script.write_text(
        f'''#!/bin/bash
set -euo pipefail
HOST=127.0.0.1
PORT={port}
TOKEN={token}
if [[ "${{1:-}}" == reset ]]; then
  method=POST; path=/reset; body=''
elif [[ "${{1:-}}" == stats ]]; then
  method=GET; path=/stats; body=''
elif [[ $# -eq 1 ]]; then
  method=POST; path=/step
  body=$(python3 -c 'import json,sys; print(json.dumps({{"action":sys.argv[1]}}))' "$1")
else
  echo 'usage: ./nh.sh reset|stats|<action>' >&2; exit 2
fi
args=(-sS --noproxy '*' -X "$method" "http://$HOST:$PORT$path" -H "Authorization: Bearer $TOKEN")
[[ -z "$body" ]] || args+=(-H 'Content-Type: application/json' -d "$body")
curl "${{args[@]}}" | (cd /tmp && python3 -c '
import json, sys
d=json.load(sys.stdin)
if d.get("error"):
    print("ERROR:", d["error"]); raise SystemExit(1)
if d.get("warning"): print("WARNING:", d["warning"])
if "observation" in d: print(d["observation"])
print("---")
s=d.get("stats", {{}})
if s:
    print("Score:{{}} HP:{{}}/{{}} Dlvl:{{}} XL:{{}} Steps:{{}}".format(
        s.get("score",0), s.get("hp",0), s.get("max_hp",0),
        s.get("dungeon_level",0), s.get("exp_level",0), s.get("steps",0)))
if d.get("game_over"):
    print("GAME OVER: {{}} | Final Score: {{}}".format(
        s.get("death_reason",""), s.get("max_score",0)))
')
''',
        encoding="utf-8",
    )
    # The solver only needs to read and execute the bridge. Removing owner write
    # permission prevents an accidental shell redirection from truncating it.
    os.chmod(script, 0o500)


class GameBridge:
    def __init__(
        self, controller: ChallengeNetHackController, output: Path, token: str,
    ) -> None:
        self.controller = controller
        self.output = output
        self.token = token
        self.lock = threading.Lock()
        self.reset_count = 0
        self.request_count = 0
        self.last_activity = time.monotonic()
        self.started = time.time()
        self.milestones: set[int] = set()
        self.trace_path = output / "nh_http_trace.jsonl"
        self.state_path = output / "state.json"
        self._persist("created")

    def _stats(self) -> dict[str, Any]:
        observed = self.controller.observe()
        status = observed["status"]
        metrics = self.controller.metrics
        return {
            "steps": int(metrics["primitive_actions"]),
            "score": int(metrics["final_score"]),
            "max_score": int(metrics["max_score"]),
            "dungeon_level": int(metrics["final_depth"]),
            "max_dungeon_level": int(metrics["max_depth"]),
            "exp_level": int(metrics["final_experience_level"]),
            "max_exp_level": int(metrics["max_experience_level"]),
            "hp": int(status.get("hitpoints", 0)),
            "max_hp": int(status.get("max_hitpoints", status.get("hitpoints_max", 0))),
            "game_over": self.controller.finished,
            "death_reason": str(metrics.get("death_cause") or metrics.get("end_reason") or ""),
        }

    def _observation(self) -> str:
        observed = self.controller.observe()
        rendered = str(observed.get("observation", ""))
        if len(rendered.encode("utf-8")) > 32 * 1024:
            raise RuntimeError("public observation exceeds 32 KiB")
        return rendered

    def _payload(self, *, include_observation: bool = True) -> dict[str, Any]:
        value: dict[str, Any] = {
            "stats": self._stats(),
            "game_over": self.controller.finished,
        }
        if include_observation:
            value["observation"] = self._observation()
        return value

    def _persist(self, phase: str) -> None:
        _atomic_json(self.state_path, {
            "schema_version": SCHEMA,
            "phase": phase,
            "updated_epoch_seconds": time.time(),
            "request_count": self.request_count,
            "reset_count": self.reset_count,
            "metrics": self.controller.metrics,
            "outcome": self.controller.state.outcome,
            "termination": self.controller.state.termination,
        })

    def request(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.lock:
            self.request_count += 1
            self.last_activity = time.monotonic()
            request_row = {
                "type": "request", "index": self.request_count,
                "epoch_seconds": time.time(), "method": method, "path": path,
                "body": body,
            }
            try:
                if method == "POST" and path == "/reset":
                    if self.reset_count:
                        self.controller.forfeit("second reset attempted")
                        status, value = 403, {"error": "Max resets (1) reached"}
                    else:
                        self.reset_count = 1
                        self.controller.reset()
                        status, value = 200, self._payload()
                elif method == "GET" and path == "/stats":
                    status, value = 200, self._payload(include_observation=True)
                elif method == "POST" and path == "/step":
                    if self.reset_count != 1:
                        status, value = 409, {"error": "Call ./nh.sh reset first"}
                    elif self.controller.finished:
                        status, value = 200, self._payload()
                    else:
                        action = body.get("action")
                        if not isinstance(action, str) or not action:
                            status, value = 400, {"error": "Missing action"}
                        else:
                            result = self.controller.step(
                                action, request_id=self.request_count,
                            )
                            value = self._payload()
                            value["reward"] = result.get("reward")
                            value["warning"] = result.get("warning")
                            status = 200
                            used = int(self.controller.metrics["primitive_actions"])
                            for milestone in (1000, 2000, 5000, 10000):
                                if used >= milestone and milestone not in self.milestones:
                                    self.milestones.add(milestone)
                                    _append_jsonl(self.output / "milestones.jsonl", {
                                        "milestone": milestone,
                                        "elapsed_seconds": time.time() - self.started,
                                        "metrics": self.controller.metrics,
                                        "epoch_seconds": time.time(),
                                    })
                else:
                    status, value = 404, {"error": f"Unknown endpoint: {method} {path}"}
            except Exception as exc:
                status, value = 400, {"error": str(exc), "error_type": type(exc).__name__}
            _append_jsonl(self.trace_path, {
                **request_row, "status": status, "response": value,
            })
            self._persist("finished" if self.controller.finished else "running")
            return status, value


class Handler(BaseHTTPRequestHandler):
    bridge: GameBridge

    def _reply(self, method: str) -> None:
        authorization = self.headers.get("Authorization", "")
        if authorization != f"Bearer {self.bridge.token}":
            status, value = 403, {"error": "invalid capability"}
        else:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {}
            status, value = self.bridge.request(method, self.path, body)
        encoded = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802
        self._reply("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._reply("POST")

    def log_message(self, _format: str, *_args: Any) -> None:
        return


def _game_server(bridge: GameBridge) -> HTTPServer:
    """Serve every NLE operation on one stable thread.

    NLE's native game state is not thread-safe. A ThreadingHTTPServer can run
    sequential requests on different handler threads even when GameBridge
    serializes them, which has caused reproducible native NetHack segfaults.
    Each actor has exactly one local client, so a single-threaded server is the
    correct execution model.
    """

    Handler.bridge = bridge
    return HTTPServer(("127.0.0.1", 0), Handler)


def _session_id(path: Path, transport: str) -> str | None:
    if not path.is_file():
        return None
    found: list[str] = []
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            value = row.get("thread_id") if transport == "codex" else row.get("session_id")
            if isinstance(value, str) and value and value not in found:
                found.append(value)
    return found[0] if len(found) == 1 else None


def _explicit_rate_limit(path: Path, offset: int) -> bool:
    """Return true only for a terminal CLI event that declares a 429."""

    rows: list[dict[str, Any]] = []
    with path.open("rb") as handle:
        handle.seek(offset)
        for raw in handle:
            try:
                value = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(value, dict):
                rows.append(value)
    if not rows:
        return False
    terminal = rows[-1]
    terminal_error = terminal.get("error")
    if isinstance(terminal_error, dict):
        terminal_error = terminal_error.get("message")
    if (
        terminal.get("type") == "turn.failed"
        and isinstance(terminal_error, str)
        and "rate limit exceeded" in terminal_error.lower()
    ):
        return True
    if terminal.get("terminal_reason") != "api_error":
        return False
    return any(
        row.get("error") == "rate_limit"
        or (
            row.get("type") == "system"
            and row.get("subtype") == "api_retry"
            and row.get("error_status") == 429
        )
        for row in rows
    )


def _provider_retry_delays(path: Path, offset: int) -> tuple[int, list[float]]:
    """Read newly emitted provider-retry notices and return advertised delays."""

    delays: list[float] = []
    if not path.is_file():
        return offset, delays
    with path.open("rb") as handle:
        handle.seek(offset)
        for raw in handle:
            try:
                row = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(row, dict) or row.get("subtype") != "api_retry":
                continue
            if row.get("error_status") != 429 and row.get("error") != "rate_limit":
                continue
            delay_ms = row.get("retry_delay_ms")
            if isinstance(delay_ms, (int, float)) and not isinstance(delay_ms, bool):
                delays.append(max(0.0, min(float(delay_ms) / 1000.0, 3600.0)))
        return handle.tell(), delays


def _wait_for_rate_limit(
    controller: ChallengeNetHackController,
    *,
    seconds: float,
    prior_infrastructure_wait_seconds: float,
    game_wall_seconds: int,
) -> tuple[bool, float]:
    del prior_infrastructure_wait_seconds, game_wall_seconds
    started = time.monotonic()
    deadline = time.monotonic() + seconds
    while not controller.finished and time.monotonic() < deadline:
        filesystem = os.statvfs("/home/harman")
        if filesystem.f_bavail * filesystem.f_frsize < 500 * 1024**3:
            controller.truncate("disk_floor")
            return False, time.monotonic() - started
        time.sleep(min(5.0, max(0.0, deadline - time.monotonic())))
    return not controller.finished, time.monotonic() - started


def _agent_command(args: argparse.Namespace, workspace: Path, session_id: str | None) -> list[str]:
    if args.transport == "codex":
        command = [
            args.agent_executable, "exec", "--model", args.model,
            "--sandbox", "danger-full-access", "--skip-git-repo-check",
            "--ignore-user-config", "--ignore-rules", "--strict-config", "--json",
            "-C", str(workspace),
        ]
        if session_id:
            command.extend(["resume", session_id])
        command.append("-")
        return command
    command = [
        args.agent_executable, "--print", "--model", args.model,
        "--strict-mcp-config", "--permission-mode", "acceptEdits",
        "--permission-prompts", "none", "--tools", "Bash", "Read", "Write",
        "Edit", "Glob", "Grep", "Skill",
        "--allowedTools", "Bash,Read,Write,Edit,Glob,Grep,Skill",
        "--setting-sources", "project", "--mcp-config", '{"mcpServers":{}}',
        "--no-chrome", "--output-format", "stream-json", "--verbose",
    ]
    if session_id:
        command.extend(["--resume", session_id])
    return command


def _isolated_agent_command(
    command: list[str],
    *,
    workspace: Path,
    runtime: Path,
    read_only_paths: Sequence[tuple[Path, str]] = (),
) -> list[str]:
    """Restrict an agent to its workspace without disabling provider network access."""

    bubblewrap = shutil.which("bwrap")
    if not bubblewrap:
        raise RuntimeError("filesystem isolation requested but bwrap is unavailable")
    isolated = [
        bubblewrap, "--die-with-parent", "--new-session", "--unshare-pid",
        *_minimal_sandbox_root(include_meta_credentials=True),
        "--proc", "/proc", "--dev-bind", "/dev", "/dev", "--tmpfs", "/tmp",
    ]
    isolated.extend([
        "--dir", str(ISOLATED_WORKSPACE),
        "--bind", str(workspace), str(ISOLATED_WORKSPACE),
        "--dir", str(ISOLATED_RUNTIME),
        "--bind", str(runtime), str(ISOLATED_RUNTIME),
    ])
    for source, destination in read_only_paths:
        if not destination.startswith("/home/harman/evidence/"):
            raise RuntimeError(f"unsafe evidence mount destination: {destination}")
        isolated.extend(["--dir", destination, "--ro-bind", str(source), destination])
    isolated.extend([
        "--setenv", "HOME", str(ISOLATED_RUNTIME / "home"),
        "--setenv", "CODEX_HOME", str(ISOLATED_RUNTIME / "codex_home"),
        "--setenv", "CLAUDE_CONFIG_DIR", str(ISOLATED_RUNTIME / "claude_config"),
        "--chdir", str(ISOLATED_WORKSPACE), "--",
    ])
    return isolated + command


def _minimal_sandbox_root(*, include_meta_credentials: bool = False) -> list[str]:
    """Build a root without recursively cloning unrelated host mount points."""

    arguments = ["--tmpfs", "/"]
    for source in ("/usr", "/etc", "/bin", "/lib", "/lib64"):
        if Path(source).exists():
            arguments.extend(["--dir", source, "--ro-bind", source, source])
    if include_meta_credentials and Path("/var/facebook").exists():
        arguments.extend([
            "--dir", "/var", "--dir", "/var/facebook",
            "--ro-bind", "/var/facebook", "/var/facebook",
        ])
    return arguments


def _tree_manifest(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            result[path.relative_to(root).as_posix()] = _file_sha256(path)
    return result


def _stable_tree_manifest(
    root: Path,
    *,
    stable_seconds: float = 3.0,
    timeout_seconds: float = 30.0,
    poll_seconds: float = 0.1,
) -> tuple[dict[str, str], bool]:
    """Wait for late agent children to finish workspace writes before sealing."""

    manifest = _tree_manifest(root)
    stable_since = time.monotonic()
    deadline = stable_since + timeout_seconds
    while True:
        now = time.monotonic()
        time.sleep(max(0.0, min(poll_seconds, deadline - now)))
        current = _tree_manifest(root)
        now = time.monotonic()
        if current != manifest:
            manifest = current
            stable_since = now
        if now - stable_since >= stable_seconds:
            return manifest, True
        if now >= deadline:
            return manifest, False


def _service_cgroup_procs_path() -> Path | None:
    """Return this dedicated systemd service's cgroup.procs, if applicable."""

    try:
        entries = Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    unified = next((line[3:] for line in entries if line.startswith("0::")), None)
    if not unified or not unified.endswith(".service"):
        return None
    return Path("/sys/fs/cgroup") / unified.lstrip("/") / "cgroup.procs"


def _terminate_service_children(
    *, grace_seconds: float = 2.0, poll_seconds: float = 0.05,
) -> dict[str, Any]:
    """Drain surviving agent descendants from this attempt's private cgroup."""

    service_managed = os.environ.get("SYSTEMD_EXEC_PID") == str(os.getpid())
    procs_path = _service_cgroup_procs_path()
    if procs_path is None:
        return {
            "service_managed": service_managed,
            "available": False, "terminated": [], "killed": [], "remaining": None,
        }

    own_pid = os.getpid()

    def members() -> list[int] | None:
        try:
            if not procs_path.is_file():
                return None
            return sorted({
                int(value)
                for member_path in procs_path.parent.rglob("cgroup.procs")
                for value in member_path.read_text().split()
                if int(value) != own_pid
            })
        except (OSError, ValueError):
            return None

    terminated = members()
    if terminated is None:
        return {
            "service_managed": True,
            "available": False, "terminated": [], "killed": [], "remaining": None,
        }
    for pid in terminated:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + grace_seconds
    while members() and time.monotonic() < deadline:
        time.sleep(poll_seconds)
    killed = members()
    if killed is None:
        return {
            "service_managed": True,
            "available": False, "terminated": terminated, "killed": [],
            "remaining": None,
        }
    for pid in killed:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    deadline = time.monotonic() + grace_seconds
    while members() and time.monotonic() < deadline:
        time.sleep(poll_seconds)
    remaining = members()
    if remaining is None:
        return {
            "service_managed": True,
            "available": False, "terminated": terminated, "killed": killed,
            "remaining": None,
        }
    return {
        "service_managed": True,
        "available": True,
        "terminated": terminated,
        "killed": killed,
        "remaining": remaining,
    }


def _run(args: argparse.Namespace) -> int:
    output = Path(args.output_dir).absolute()
    if output.is_symlink():
        raise RuntimeError(f"unsafe output symlink: {output}")
    if output.exists():
        existing = {path.name for path in output.iterdir()}
        if existing != {"dispatch.json"} or not (output / "dispatch.json").is_file():
            raise RuntimeError(f"output already contains runner data: {output}")
    else:
        output.mkdir(parents=True, mode=0o700)
    dispatch_path = output / "dispatch.json"
    dispatch = (
        json.loads(dispatch_path.read_text(encoding="utf-8"))
        if dispatch_path.is_file() else None
    )
    workspace = output / "workspace"
    workspace.mkdir(mode=0o700)
    inventory = Path(args.inventory).absolute() if args.inventory else None
    if inventory is not None:
        validate_final_inventory(inventory, transport=args.transport)
    binding = materialize_native_workspace(
        inventory, workspace, transport=args.transport,
        base_instructions=base_instructions(args.transport),
        project_inventory=True,
        direct_native_inventory=True,
    )
    capabilities_path = workspace / "CAPABILITIES.md"
    capabilities_path.write_text(
        capabilities_guide(transport=args.transport), encoding="utf-8",
    )
    capabilities_path.chmod(0o400)
    workspace_api_path = workspace / "nethack_workspace.py"
    shutil.copy2(Path(__file__).with_name("nethack_workspace.py"), workspace_api_path)
    workspace_api_path.chmod(0o400)
    memory = workspace / "memory"
    memory.mkdir(mode=0o700, exist_ok=True)
    memory_main = memory / "main.md"
    if not memory_main.exists():
        memory_main.write_text(
            "# Episode Memory\n\n"
            "Track durable state, hypotheses, maps, inventory, and plans here.\n",
            encoding="utf-8",
        )
    controller = ChallengeNetHackController(
        seed=(args.seed_core, args.seed_disp),
        trace_path=output / "game_trace.jsonl",
        max_primitive_actions=args.max_primitive_actions,
    )
    actions = controller.legal_actions()
    prompt_source = Path(args.game_prompt_source).absolute()
    game_doc = _extract_yippee_game_doc(
        prompt_source,
        "\n".join(f"{row['action']}: {row['description']}" for row in actions),
    )
    (workspace / "GAME.md").write_text(game_doc, encoding="utf-8")
    (workspace / "INTERFACE.md").write_text(_interface_doc(actions), encoding="utf-8")
    token = secrets.token_hex(32)
    bridge = GameBridge(controller, output, token)
    httpd = _game_server(bridge)
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    _write_nh_script(workspace, int(httpd.server_address[1]), token)
    runtime = _prepare_runtime_trees(output)
    events = output / "agent_events.jsonl"
    stderr_path = output / "agent_stderr.log"
    initial_prompt = solver_prompt(args.transport)
    (output / "solver_prompt.txt").write_text(initial_prompt, encoding="utf-8")
    initial_workspace = _tree_manifest(workspace)
    agent_version = subprocess.run(
        [args.agent_executable, "--version"], text=True, capture_output=True,
        timeout=30, check=True,
    ).stdout.strip()
    manifest = {
        "schema_version": SCHEMA,
        "model": args.model, "model_tag": args.model_tag,
        "transport": args.transport, "checkpoint": args.checkpoint,
        "repetition": args.repetition, "episode_id": args.episode_id,
        "seed_sha256": hashlib.sha256(
            _canonical([args.seed_core, args.seed_disp]).encode()
        ).hexdigest(),
        "character": "val-dwa-law-fem",
        "environment": controller.backend_manifest,
        "max_episode_steps": args.max_primitive_actions,
        "trace_schema_version": 2,
        "max_primitive_actions": args.max_primitive_actions,
        "game_wall_seconds": args.game_wall_seconds,
        "inactivity_seconds": 600,
        "agent_executable": args.agent_executable,
        "agent_executable_sha256": _file_sha256(Path(args.agent_executable)),
        "agent_cli_version": agent_version,
        "source_commit": args.source_commit,
        "game_prompt_source_sha256": _file_sha256(prompt_source),
        "capabilities_sha256": _file_sha256(capabilities_path),
        "nethack_workspace_sha256": _file_sha256(workspace_api_path),
        "native_workspace_binding": binding,
        "initial_workspace_manifest": initial_workspace,
        "started_epoch_seconds": time.time(),
    }
    if dispatch is not None:
        manifest["attempt_id"] = dispatch.get("attempt_id")
        manifest["attempt_ordinal"] = dispatch.get("attempt_ordinal")
        manifest["dispatch_sha256"] = _file_sha256(dispatch_path)
    _atomic_json(output / "launch_manifest.json", manifest)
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
        "NETHACK_WORKSPACE_ROOT": str(
            ISOLATED_WORKSPACE if getattr(args, "filesystem_isolation", False)
            else workspace
        ),
        "PYTHONPATH": str(
            ISOLATED_WORKSPACE
            if getattr(args, "filesystem_isolation", False)
            else workspace
        ),
        "PATH": "/usr/local/bin/codex_cli:/usr/local/bin/claude_code/os:/usr/bin:/bin",
    })
    return_code: int | None = None
    session_id: str | None = None
    invocation = 0
    no_progress_exits = 0
    consecutive_rate_limit_recoveries = 0
    total_rate_limit_recoveries = 0
    infrastructure_wait_seconds = 0.0
    game_started_monotonic = time.monotonic()
    try:
        while not controller.finished:
            if (
                args.game_wall_seconds > 0
                and time.monotonic() - game_started_monotonic
                - infrastructure_wait_seconds >= args.game_wall_seconds
            ):
                controller.truncate("game_wall_time_limit")
                break
            invocation += 1
            # A native CLI can return a planning-only message before it invokes
            # nh.sh. Until the server records its sole reset, the next turn must
            # still receive the start prompt; the continuation prompt correctly
            # forbids reset only after a game has actually begun.
            prompt = initial_prompt if bridge.reset_count == 0 else CONTINUATION_PROMPT
            before_actions = int(controller.metrics["primitive_actions"])
            _append_jsonl(output / "agent_invocations.jsonl", {
                "record_type": "start",
                "invocation": invocation, "epoch_seconds": time.time(),
                "session_id_sha256": (
                    hashlib.sha256(session_id.encode()).hexdigest() if session_id else None
                ),
                "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            })
            isolated = bool(getattr(args, "filesystem_isolation", False))
            command_workspace = ISOLATED_WORKSPACE if isolated else workspace
            command = _agent_command(args, command_workspace, session_id)
            if isolated:
                command = _isolated_agent_command(
                    command, workspace=workspace, runtime=runtime,
                )
            event_offset = events.stat().st_size if events.exists() else 0
            provider_event_offset = event_offset
            provider_wait_until = 0.0
            provider_wait_last = time.monotonic()
            provider_wait_this_invocation = 0.0
            provider_retry_events = 0
            with events.open("a", encoding="utf-8") as stdout, stderr_path.open(
                "a", encoding="utf-8"
            ) as stderr:
                process = subprocess.Popen(
                    command, cwd=("/" if isolated else workspace), env=environment,
                    stdin=subprocess.PIPE,
                    stdout=stdout, stderr=stderr, text=True, start_new_session=True,
                )
                assert process.stdin is not None
                process.stdin.write(prompt)
                process.stdin.close()
                last_observed_activity = time.monotonic()
                event_size = events.stat().st_size
                while process.poll() is None:
                    now = time.monotonic()
                    provider_wait_this_invocation += max(
                        0.0, min(now, provider_wait_until) - provider_wait_last,
                    )
                    provider_wait_last = now
                    provider_event_offset, retry_delays = _provider_retry_delays(
                        events, provider_event_offset,
                    )
                    for retry_delay in retry_delays:
                        provider_retry_events += 1
                        provider_wait_until = max(
                            provider_wait_until, time.monotonic() + retry_delay,
                        )
                    current_size = events.stat().st_size
                    if current_size != event_size or bridge.last_activity > last_observed_activity:
                        event_size = current_size
                        last_observed_activity = time.monotonic()
                    if controller.finished:
                        os.killpg(process.pid, signal.SIGTERM)
                        break
                    if time.monotonic() - last_observed_activity >= 600:
                        controller.truncate("native_agent_inactivity_limit")
                        os.killpg(process.pid, signal.SIGTERM)
                        break
                    if (
                        args.game_wall_seconds > 0
                        and time.monotonic() - game_started_monotonic
                        - infrastructure_wait_seconds
                        - provider_wait_this_invocation
                        >= args.game_wall_seconds
                    ):
                        controller.truncate("game_wall_time_limit")
                        os.killpg(process.pid, signal.SIGTERM)
                        break
                    filesystem = os.statvfs("/home/harman")
                    if filesystem.f_bavail * filesystem.f_frsize < 500 * 1024**3:
                        controller.truncate("disk_floor")
                        os.killpg(process.pid, signal.SIGTERM)
                        break
                    time.sleep(2)
                now = time.monotonic()
                provider_wait_this_invocation += max(
                    0.0, min(now, provider_wait_until) - provider_wait_last,
                )
                try:
                    return_code = process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    return_code = process.wait(timeout=30)
                child_cleanup = _terminate_service_children()
                if (
                    child_cleanup["terminated"]
                    or child_cleanup["remaining"]
                    or (
                        child_cleanup["service_managed"]
                        and not child_cleanup["available"]
                    )
                ):
                    _append_jsonl(output / "agent_recoveries.jsonl", {
                        "type": "agent_descendant_cleanup",
                        "invocation": invocation,
                        **child_cleanup,
                        "epoch_seconds": time.time(),
                    })
                if child_cleanup["service_managed"] and (
                    not child_cleanup["available"] or child_cleanup["remaining"]
                ):
                    controller.truncate("agent_descendant_cleanup_failure")
            if provider_wait_this_invocation:
                infrastructure_wait_seconds += provider_wait_this_invocation
                _append_jsonl(output / "agent_recoveries.jsonl", {
                    "type": "provider_retry_wait_finished",
                    "invocation": invocation,
                    "retry_events": provider_retry_events,
                    "waited_seconds": provider_wait_this_invocation,
                    "epoch_seconds": time.time(),
                })
            after_actions = int(controller.metrics["primitive_actions"])
            _append_jsonl(output / "agent_invocations.jsonl", {
                "record_type": "complete",
                "invocation": invocation,
                "epoch_seconds": time.time(),
                "before_actions": before_actions,
                "after_actions": after_actions,
                "action_delta": after_actions - before_actions,
                "return_code": return_code,
                "controller_finished": controller.finished,
                "termination": controller.state.termination,
                "session_id_sha256": (
                    hashlib.sha256(session_id.encode()).hexdigest()
                    if session_id else None
                ),
            })
            if controller.finished:
                break
            discovered = _session_id(events, args.transport)
            if discovered is None:
                controller.truncate("native_agent_session_unavailable")
                break
            session_id = discovered
            if (
                return_code != 0
                and _explicit_rate_limit(events, event_offset)
            ):
                consecutive_rate_limit_recoveries += 1
                total_rate_limit_recoveries += 1
                base = max(0, int(getattr(args, "rate_limit_backoff_seconds", 60)))
                delay = min(
                    600, base * (2 ** min(consecutive_rate_limit_recoveries - 1, 3))
                )
                if delay:
                    delay += int(hashlib.sha256(args.episode_id.encode()).hexdigest()[:4], 16) % 31
                _append_jsonl(output / "agent_recoveries.jsonl", {
                    "type": "explicit_rate_limit_backoff",
                    "invocation": invocation,
                    "return_code": return_code,
                    "delay_seconds": delay,
                    "session_id_sha256": hashlib.sha256(session_id.encode()).hexdigest(),
                    "epoch_seconds": time.time(),
                })
                can_continue, waited = _wait_for_rate_limit(
                    controller,
                    seconds=delay,
                    prior_infrastructure_wait_seconds=infrastructure_wait_seconds,
                    game_wall_seconds=args.game_wall_seconds,
                )
                infrastructure_wait_seconds += waited
                _append_jsonl(output / "agent_recoveries.jsonl", {
                    "type": "explicit_rate_limit_wait_finished",
                    "invocation": invocation,
                    "waited_seconds": waited,
                    "can_continue": can_continue,
                    "epoch_seconds": time.time(),
                })
                if can_continue:
                    no_progress_exits = 0
                    continue
                break
            if return_code == 0:
                consecutive_rate_limit_recoveries = 0
                no_progress_exits = (
                    no_progress_exits + 1 if after_actions == before_actions else 0
                )
            if return_code != 0 or no_progress_exits >= 8:
                controller.truncate(
                    "native_agent_process_failure" if return_code else "native_agent_repeated_clean_exit"
                )
                break
    finally:
        httpd.shutdown()
        httpd.server_close()
        server_thread.join(timeout=10)
        controller.record_model_decisions(invocation)
        if not controller.finished:
            controller.truncate("native_agent_wrapper_exit")
        controller.export_transcript(output / "transcript.json", episode_id=args.episode_id)
        bridge._persist("finished")
        controller.close()
    final_child_cleanup = _terminate_service_children()
    final_workspace_manifest, workspace_quiesced = _stable_tree_manifest(workspace)
    final = {
        **manifest,
        "finished_epoch_seconds": time.time(),
        "return_code": return_code,
        "agent_invocations": invocation,
        "rate_limit_recoveries": total_rate_limit_recoveries,
        "infrastructure_wait_seconds": infrastructure_wait_seconds,
        "session_id_sha256": (
            hashlib.sha256(session_id.encode()).hexdigest() if session_id else None
        ),
        "metrics": controller.metrics,
        "outcome": controller.state.outcome,
        "termination": controller.state.termination,
        "final_workspace_manifest": final_workspace_manifest,
        "workspace_seal": {
            "service_managed": final_child_cleanup["service_managed"],
            "cgroup_available": final_child_cleanup["available"],
            "terminated_descendants": len(final_child_cleanup["terminated"]),
            "killed_descendants": len(final_child_cleanup["killed"]),
            "remaining_descendants": final_child_cleanup["remaining"],
            "manifest_quiesced": workspace_quiesced,
        },
    }
    termination = str(controller.state.termination or "")
    checkpoint_eligible = is_checkpoint_eligible_termination(
        termination,
        primitive_actions=int(controller.metrics["primitive_actions"]),
        game_wall_seconds=int(args.game_wall_seconds),
    )
    final["eligibility"] = {
        "eligible_for_checkpoint": checkpoint_eligible,
        "reason": (
            "scored_agent_terminal"
            if termination == "native_agent_repeated_clean_exit" and checkpoint_eligible
            else "planned_terminal" if checkpoint_eligible
            else f"infrastructure_or_nonterminal:{termination or 'missing'}"
        ),
    }
    _atomic_json(output / "result.json", final)
    _atomic_json(output / "artifact_manifest.json", {
        path.name: _file_sha256(path)
        for path in sorted(output.iterdir()) if path.is_file()
    })
    return 0


def _init(args: argparse.Namespace) -> int:
    root = Path(args.run_root).absolute()
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    # Retain the profile input as a launch provenance dependency, but use the
    # reference Meta-ICL schedule: ten fresh consecutive seeds per checkpoint.
    profile_path = Path(args.seed_profile).absolute()
    json.loads(profile_path.read_text(encoding="utf-8"))
    base_seed = int(getattr(args, "base_seed", 0))
    pairs = [[base_seed + index, base_seed + index] for index in range(10)]
    config = {
        "schema_version": "nethack-yippee-native-campaign.v4",
        "models": {
            "sol": ["codex", "gpt-5.6-sol"],
            "luna": ["codex", "gpt-5.6-luna"],
            "opus5": ["claude", "claude-opus-5"],
            "opus48": ["claude", "claude-opus-4-8"],
            "sonnet5": ["claude", "claude-sonnet-5"],
        },
        "checkpoints": list(range(21)),
        "games_per_checkpoint": 10,
        "splits": ["train"],
        "character": "val-dwa-law-fem",
        "seed_pairs_checkpoint_000": pairs,
        "seed_schedule": {
            "formula": "checkpoint * games_per_checkpoint + repetition",
            "base_seed": base_seed,
            "core_equals_display": True,
        },
        "replacement_seed_policy": {
            "mode": "same_seed",
            "grandfathered_different_seed_slots": [],
            "requires_fresh_attempt_workspace": True,
            "prior_attempt_visible_to_actor": False,
        },
        "replacement_seeds": {},
        "seed_profile_sha256": _file_sha256(profile_path),
        "source_commit": args.source_commit,
        "max_primitive_actions": getattr(args, "max_primitive_actions", 10_000),
        "game_wall_seconds": getattr(args, "game_wall_seconds", 0),
        "unit_prefix": getattr(args, "unit_prefix", "meta-icl-nhv4"),
        "systemd_slice": getattr(args, "systemd_slice", "nethack-v4.slice"),
        "guard_unit": getattr(
            args, "guard_unit", "meta-icl-nethack-v4-diskguard-500g.service"
        ),
        "worker_cpu_quota_percent": getattr(args, "worker_cpu_quota_percent", 800),
        "worker_memory_max": getattr(args, "worker_memory_max", "24G"),
        "attempt_layout_version": 1,
        "max_infrastructure_attempts": 6,
        # Bubblewrap isolation is implemented but must pass real Codex and
        # Claude transport canaries before a campaign opts in.
        "filesystem_isolation": False,
    }
    _atomic_json(root / "campaign.json", config)
    for tag in config["models"]:
        inventory = root / tag / "checkpoints" / "checkpoint_000" / "inventory"
        inventory.mkdir(parents=True, mode=0o700)
        initialize_registries(inventory)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init-campaign")
    init.add_argument("--run-root", required=True)
    init.add_argument("--seed-profile", required=True)
    init.add_argument("--source-commit", required=True)
    init.add_argument("--base-seed", type=int, default=0)
    init.add_argument("--max-primitive-actions", type=int, default=10_000)
    init.add_argument("--game-wall-seconds", type=int, default=0)
    init.add_argument("--unit-prefix", default="meta-icl-nhv4")
    init.add_argument("--systemd-slice", default="nethack-v4.slice")
    init.add_argument(
        "--guard-unit", default="meta-icl-nethack-v4-diskguard-500g.service"
    )
    init.add_argument("--worker-cpu-quota-percent", type=int, default=800)
    init.add_argument("--worker-memory-max", default="24G")
    run = sub.add_parser("run")
    run.add_argument("--output-dir", required=True)
    run.add_argument("--inventory")
    run.add_argument("--transport", choices=("codex", "claude"), required=True)
    run.add_argument("--model", required=True)
    run.add_argument("--model-tag", required=True)
    run.add_argument("--seed-core", type=int, required=True)
    run.add_argument("--seed-disp", type=int, required=True)
    run.add_argument("--checkpoint", type=int, required=True)
    run.add_argument("--repetition", type=int, required=True)
    run.add_argument("--episode-id", required=True)
    run.add_argument("--agent-executable", required=True)
    run.add_argument("--source-commit", required=True)
    run.add_argument("--game-prompt-source", required=True)
    run.add_argument("--max-primitive-actions", type=int, default=10_000)
    run.add_argument("--game-wall-seconds", type=int, default=0)
    run.add_argument("--rate-limit-backoff-seconds", type=int, default=60)
    run.add_argument("--filesystem-isolation", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return _init(args) if args.command == "init-campaign" else _run(args)


if __name__ == "__main__":
    raise SystemExit(main())
