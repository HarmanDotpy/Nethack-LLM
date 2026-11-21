"""NetHack coding-agent protocol with native skills and consolidated reflection.

This module is intentionally NetHack-specific.  It does not alter the shared
Chess, Go, or Hex failure-analysis protocol.
"""

from __future__ import annotations

import ast
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
from typing import Any, Iterable, Mapping, Sequence


FAILURES_PATH = "meta/failures.json"
ARTIFACTS_PATH = "meta/artifacts.json"
CANDIDATE_REVIEW_PATH = "candidate_review.json"
CONSOLIDATION_DECISION_PATH = "consolidation_decision.json"
NATIVE_SKILLS_DIRECTORY = "native_skills"
DIRECT_NATIVE_SKILL_DIRECTORIES = {
    "codex": ".agents/skills",
    "claude": ".claude/skills",
}
DIRECT_NATIVE_INSTRUCTION_FILES = {
    "codex": "AGENTS.md",
    "claude": "CLAUDE.md",
}

FAILURE_STAGES = frozenset({
    "exploration", "analysis", "formulation", "format", "verification",
})
FAILURE_STATUSES = frozenset({"active", "mitigated", "merged"})
ARTIFACT_STATUSES = frozenset({"active", "retired"})
ARTIFACT_KINDS = frozenset({
    "python_tool", "action_skill", "agent_skill", "strategy", "memory",
    "instruction", "reference",
})
SAFE_IMPORTS = frozenset({
    "__future__", "argparse", "array", "bisect", "collections", "copy",
    "dataclasses", "decimal", "enum", "fractions", "functools", "heapq",
    "itertools", "json", "math", "operator", "os", "pathlib", "re",
    "shlex", "statistics", "string", "subprocess", "sys", "time", "typing",
})
TEST_ONLY_IMPORTS = frozenset({"unittest"})
DIRECT_SAFE_IMPORTS = frozenset({
    "__future__", "argparse", "array", "base64", "bisect", "collections",
    "copy", "csv", "dataclasses", "datetime", "decimal", "enum",
    "fractions", "functools", "hashlib", "heapq", "html", "itertools",
    "json", "math", "nethack_workspace", "operator", "re", "shlex",
    "statistics", "string", "struct", "textwrap", "time", "typing",
})
DIRECT_TEST_ONLY_IMPORTS = frozenset({
    "importlib", "io", "os", "pathlib", "pytest", "shutil", "sys",
    "tempfile", "unittest",
})
NETHACK_WORKSPACE_EXPORTS = frozenset({
    "WorkspaceAccessError", "append_text", "read_text", "run_nh", "write_text",
})
FORBIDDEN_IMPORTS = frozenset({
    "asyncio", "builtins", "ctypes", "http", "importlib", "inspect",
    "multiprocessing", "nle", "pickle", "random", "requests", "shutil",
    "signal", "socket", "tempfile", "threading", "urllib",
})
FORBIDDEN_CALLS = frozenset({
    "breakpoint", "compile", "delattr", "eval", "exec", "getattr",
    "globals", "input", "locals", "open", "setattr", "vars",
    "__builtins__", "__import__",
})
FORBIDDEN_ATTRIBUTES = frozenset({
    "__bases__", "__builtins__", "__class__", "__closure__", "__code__",
    "__dict__", "__func__", "__globals__", "__loader__", "__mro__",
    "__reduce__", "__reduce_ex__", "__self__", "__spec__",
    "__subclasses__",
})
ALLOWED_SKILL_SUBDIRECTORIES = frozenset({
    "assets", "references", "scripts", "tests",
})
ALLOWED_SKILL_SUFFIXES = frozenset({".md", ".json", ".py", ".txt"})
MAX_INSTRUCTION_BYTES = 32 * 1024
MAX_SKILL_FILE_BYTES = 1024 * 1024
MAX_SKILL_TREE_BYTES = 8 * 1024 * 1024
MAX_REGISTRY_ENTRIES = 4096
MAX_REFERENCES = 65536
CHECKPOINT_MANIFEST_SCHEMA = "nethack-native-agent-checkpoint.v1"
ALLOWED_TOP_LEVEL_FILES = frozenset({"AGENTS.md", "CLAUDE.md"})
ALLOWED_TOP_LEVEL_DIRECTORIES = frozenset({
    "action_skills", "memory", "meta", "native_skills", "references",
    "strategy", "tests", "tools",
})
DIRECT_NATIVE_TOP_LEVEL_DIRECTORIES = frozenset({
    "memory", "meta", "references", "strategy", "tests", "tools",
})
ALLOWED_INVENTORY_SUFFIXES = frozenset({".json", ".md", ".py", ".txt"})

FORBIDDEN_IO_ATTRIBUTES = frozenset({
    "absolute", "chmod", "chown", "glob", "hardlink_to", "iterdir",
    "link_to", "lstat", "mkdir", "open", "read_bytes", "read_text",
    "rename", "replace", "resolve", "rglob", "rmdir", "stat", "symlink_to",
    "touch", "unlink", "walk", "write_bytes", "write_text",
})
FORBIDDEN_OS_ATTRIBUTES = frozenset({
    "chdir", "chmod", "chown", "close", "dup", "dup2", "execl", "execle",
    "execlp", "execlpe", "execv", "execve", "execvp", "execvpe", "fork",
    "forkpty", "fwalk", "kill", "killpg", "link", "listdir", "lstat",
    "makedirs", "mkdir", "open", "popen", "read", "readlink", "remove",
    "removedirs", "rename", "renames", "replace", "rmdir", "scandir",
    "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve",
    "spawnvp", "spawnvpe", "stat", "symlink", "system", "truncate",
    "unlink", "walk", "write",
})

_FAILURE_ID = re.compile(r"F-[0-9]{4,}\Z")
_ARTIFACT_ID = re.compile(r"A-[0-9]{4,}\Z")
_SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_ENTRYPOINT = re.compile(
    r"(?P<path>[^:]+):(?P<name>[A-Za-z_][A-Za-z0-9_]*)\Z"
)


class NetHackV3ProtocolError(ValueError):
    """A v3 inventory, prompt output, or workspace violates the protocol."""


def _fail(location: str, message: str) -> None:
    raise NetHackV3ProtocolError(f"{location}: {message}")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path, *, label: str) -> Any:
    if path.is_symlink() or not path.is_file():
        _fail(label, f"missing or unsafe file: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise NetHackV3ProtocolError(f"{label}: invalid JSON: {exc}") from exc


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("x", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(json.dumps(value, indent=2, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _safe_relative(value: Any, *, location: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        _fail(location, "must be a nonempty path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or "." in path.parts:
        _fail(location, "must be a normalized relative path")
    normalized = path.as_posix()
    if normalized != value:
        _fail(location, "must use normalized POSIX separators")
    return normalized


def _string(value: Any, *, location: str, maximum: int = 8192) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        _fail(location, f"must be a nonempty string of at most {maximum} characters")
    return value


def _string_list(
    value: Any, *, location: str, maximum: int = MAX_REFERENCES,
) -> list[str]:
    if not isinstance(value, list) or len(value) > maximum:
        _fail(location, "must be a bounded list")
    result: list[str] = []
    for index, item in enumerate(value):
        result.append(_string(item, location=f"{location}[{index}]"))
    if len(result) != len(set(result)):
        _fail(location, "must not contain duplicates")
    return result


def empty_failures() -> dict[str, Any]:
    return {"failures": []}


def empty_artifacts() -> dict[str, Any]:
    return {"artifacts": []}


def initialize_registries(inventory: Path) -> None:
    """Create the model-facing registries without exposing protocol iterations."""

    meta = inventory / "meta"
    meta.mkdir(parents=True, exist_ok=True, mode=0o700)
    for relative, value in (
        (FAILURES_PATH, empty_failures()), (ARTIFACTS_PATH, empty_artifacts()),
    ):
        path = inventory / relative
        if path.exists():
            continue
        _write_json(path, value)


def _inventory_manifest(root: Path) -> dict[str, str]:
    if root.is_symlink() or not root.is_dir():
        _fail("inventory", f"missing or unsafe directory: {root}")
    manifest: dict[str, str] = {}
    seen_inodes: set[tuple[int, int]] = set()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            _fail(relative, "symlinks are forbidden")
        if path.is_dir():
            continue
        if not stat.S_ISREG(mode):
            _fail(relative, "special files are forbidden")
        inode = (path.stat().st_dev, path.stat().st_ino)
        if inode in seen_inodes or path.stat().st_nlink != 1:
            _fail(relative, "hard links are forbidden")
        seen_inodes.add(inode)
        manifest[relative] = _sha256_file(path)
    return manifest


def inventory_manifest(root: Path | str) -> dict[str, str]:
    return _inventory_manifest(Path(root))


def inventory_manifest_sha256(manifest: Mapping[str, str]) -> str:
    return _sha256_bytes(_canonical_json(dict(manifest)).encode())


def build_checkpoint_manifest(
    inventory: Path | str,
    *,
    checkpoint: int,
    parent: int | None,
    transition: str,
    reflection_receipt_sha256: str | None = None,
) -> dict[str, Any]:
    if checkpoint < 0 or parent != (None if checkpoint == 0 else checkpoint - 1):
        _fail("checkpoint manifest", "checkpoint ancestry is invalid")
    if transition not in {"baseline", "consolidated", "champion_rollback"}:
        _fail("checkpoint manifest", "transition is invalid")
    if checkpoint == 0 and transition != "baseline":
        _fail("checkpoint manifest", "checkpoint 0 must be a baseline")
    if checkpoint > 0 and transition == "baseline":
        _fail("checkpoint manifest", "later checkpoints cannot be baselines")
    if checkpoint > 0 and (
        not isinstance(reflection_receipt_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", reflection_receipt_sha256) is None
    ):
        _fail("checkpoint manifest", "reflection receipt hash is required")
    manifest = inventory_manifest(inventory)
    return {
        "schema_version": CHECKPOINT_MANIFEST_SCHEMA,
        "checkpoint": checkpoint,
        "parent": parent,
        "transition": transition,
        "reflection_receipt_sha256": reflection_receipt_sha256,
        "inventory": manifest,
        "inventory_tree_sha256": inventory_manifest_sha256(manifest),
    }


def validate_checkpoint_manifest(path: Path | str) -> dict[str, Any]:
    manifest_path = Path(path)
    value = _read_json(manifest_path, label="checkpoint manifest")
    required = {
        "schema_version", "checkpoint", "parent", "transition",
        "reflection_receipt_sha256", "inventory", "inventory_tree_sha256",
    }
    if not isinstance(value, dict) or set(value) != required:
        _fail("checkpoint manifest", "has missing or unknown fields")
    checkpoint = value["checkpoint"]
    if isinstance(checkpoint, bool) or not isinstance(checkpoint, int):
        _fail("checkpoint manifest", "checkpoint must be an integer")
    inventory = manifest_path.parent / "inventory"
    expected = build_checkpoint_manifest(
        inventory,
        checkpoint=checkpoint,
        parent=value["parent"],
        transition=value["transition"],
        reflection_receipt_sha256=value["reflection_receipt_sha256"],
    )
    if value != expected:
        _fail("checkpoint manifest", "does not match the inventory or ancestry")
    return value


def _direct_native_root(transport: str) -> PurePosixPath:
    try:
        return PurePosixPath(DIRECT_NATIVE_SKILL_DIRECTORIES[transport])
    except KeyError as exc:
        _fail("transport", "must be codex or claude")
        raise AssertionError from exc


def _validate_inventory_paths(
    manifest: Mapping[str, str], *, transport: str | None = None,
) -> None:
    native_root = _direct_native_root(transport) if transport is not None else None
    allowed_files = (
        {DIRECT_NATIVE_INSTRUCTION_FILES[transport]}
        if transport is not None else ALLOWED_TOP_LEVEL_FILES
    )
    allowed_directories = (
        DIRECT_NATIVE_TOP_LEVEL_DIRECTORIES | {native_root.parts[0]}
        if native_root is not None else ALLOWED_TOP_LEVEL_DIRECTORIES
    )
    for relative in manifest:
        path = PurePosixPath(relative)
        if len(path.parts) == 1:
            if relative not in allowed_files:
                _fail(relative, "unsupported top-level inventory file")
        elif path.parts[0] not in allowed_directories:
            _fail(relative, "unsupported top-level inventory directory")
        if native_root is not None and path.parts[0] == native_root.parts[0]:
            if len(path.parts) < 4 or path.parts[:2] != native_root.parts:
                _fail(relative, "unsupported native agent configuration path")
        if path.parts[0] == "meta" and relative not in {
            FAILURES_PATH, ARTIFACTS_PATH,
        }:
            _fail(relative, "unsupported metadata file")
        if path.suffix not in ALLOWED_INVENTORY_SUFFIXES:
            _fail(relative, "unsupported inventory file type")
        lowered = {part.lower() for part in path.parts}
        forbidden_agent_parts = {".codex", "hooks", "plugins", "commands"}
        if transport is None:
            forbidden_agent_parts.update({".claude", ".agents"})
        else:
            forbidden_agent_parts.add(
                ".claude" if transport == "codex" else ".agents"
            )
        if lowered.intersection(forbidden_agent_parts):
            _fail(relative, "agent configuration and hooks are forbidden")
        if path.name in {
            ".mcp.json", "settings.json", "settings.local.json", "config.toml",
        }:
            _fail(relative, "agent or MCP configuration is forbidden")


def _validate_python(
    path: Path, *, relative: str, inventory: Path, transport: str | None = None,
) -> None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
    except (UnicodeError, SyntaxError) as exc:
        raise NetHackV3ProtocolError(f"{relative}: invalid Python: {exc}") from exc
    relative_parts = PurePosixPath(relative).parts
    native_root = _direct_native_root(transport).parts if transport else ()
    is_test = bool(
        relative_parts[:1] == ("tests",)
        or (
            native_root
            and relative_parts[:len(native_root)] == native_root
            and len(relative_parts) > len(native_root) + 1
            and relative_parts[len(native_root) + 1] == "tests"
        )
        or (
            transport is None
            and relative_parts[:1] == (NATIVE_SKILLS_DIRECTORY,)
            and len(relative_parts) > 2
            and relative_parts[2] == "tests"
        )
    )

    def local_import_exists(name: str) -> bool:
        module_parts = name.split(".")
        candidates = (
            inventory.joinpath(*module_parts),
            inventory.joinpath(*module_parts).with_suffix(".py"),
            path.parent.joinpath(*module_parts),
            path.parent.joinpath(*module_parts).with_suffix(".py"),
            inventory.joinpath("tools", *module_parts).with_suffix(".py"),
            inventory.joinpath("action_skills", *module_parts).with_suffix(".py"),
        )
        return any(
            candidate.exists() and not candidate.is_symlink()
            for candidate in candidates
        )

    def import_is_permitted(name: str) -> bool:
        root = name.split(".", 1)[0]
        if transport is None:
            if root in FORBIDDEN_IMPORTS:
                return False
            if root in SAFE_IMPORTS or (is_test and root in TEST_ONLY_IMPORTS):
                return True
        else:
            if root in DIRECT_SAFE_IMPORTS:
                return True
            if is_test and root in DIRECT_TEST_ONLY_IMPORTS:
                return True
            if root in FORBIDDEN_IMPORTS or root == "subprocess":
                return False
        return local_import_exists(name)

    def relative_import_exists(node: ast.ImportFrom) -> bool:
        current = list(PurePosixPath(relative).parent.parts)
        ascent = max(0, node.level - 1)
        if ascent > len(current):
            return False
        base = current[:len(current) - ascent]
        modules = [node.module] if node.module else [alias.name for alias in node.names]
        for module in modules:
            target = inventory.joinpath(*base, *module.split("."))
            if not any(
                candidate.exists() and not candidate.is_symlink()
                for candidate in (
                    target, target.with_suffix(".py"), target / "__init__.py",
                )
            ):
                return False
        return True

    import_aliases: dict[str, str] = {}
    pathlib_constructors: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                import_aliases[alias.asname or root] = root
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            for alias in node.names:
                import_aliases[alias.asname or alias.name] = root
                if root == "pathlib" and alias.name in {"Path", "PurePath"}:
                    pathlib_constructors.add(alias.asname or alias.name)

    path_variables: set[str] = set()

    def is_path_expression(node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in path_variables
        if isinstance(node, ast.Call):
            function = node.func
            if isinstance(function, ast.Name):
                return function.id in pathlib_constructors
            if isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
                return (
                    import_aliases.get(function.value.id) == "pathlib"
                    and function.attr in {"Path", "PurePath"}
                )
        if isinstance(node, ast.Attribute):
            return is_path_expression(node.value)
        return False

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if value is not None and is_path_expression(value):
                path_variables.update(
                    target.id for target in targets if isinstance(target, ast.Name)
                )

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
            for name in names:
                if not import_is_permitted(name):
                    _fail(relative, f"import is not permitted: {name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if transport is None:
                    _fail(relative, "relative imports are forbidden")
                if not relative_import_exists(node):
                    _fail(relative, "relative import does not resolve inside inventory")
            else:
                full_name = node.module or ""
                name = full_name.split(".", 1)[0]
                if not import_is_permitted(full_name):
                    _fail(relative, f"import is not permitted: {full_name}")
                if name == "nethack_workspace":
                    for alias in node.names:
                        if (
                            alias.name == "*"
                            or alias.name not in NETHACK_WORKSPACE_EXPORTS
                        ):
                            _fail(
                                relative,
                                "nethack_workspace exposes only: "
                                + ", ".join(sorted(NETHACK_WORKSPACE_EXPORTS)),
                            )
                if transport is not None and not is_test and name == "os":
                    for alias in node.names:
                        if alias.name in FORBIDDEN_OS_ATTRIBUTES:
                            _fail(
                                relative,
                                f"direct os operation is forbidden: {alias.name}",
                            )
        elif (
            isinstance(node, ast.Name)
            and node.id in FORBIDDEN_CALLS
            and not (transport is not None and is_test and node.id == "open")
        ):
            _fail(relative, f"name is forbidden: {node.id}")
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRIBUTES:
                _fail(relative, f"attribute is forbidden: {node.attr}")
            if (
                transport is not None
                and not is_test
                and node.attr in FORBIDDEN_IO_ATTRIBUTES
                and is_path_expression(node.value)
            ):
                _fail(relative, f"direct filesystem operation is forbidden: {node.attr}")
            if (
                transport is not None
                and not is_test
                and isinstance(node.value, ast.Name)
                and import_aliases.get(node.value.id) == "os"
                and node.attr in FORBIDDEN_OS_ATTRIBUTES
            ):
                _fail(relative, f"direct os operation is forbidden: {node.attr}")
            if (
                transport is not None
                and isinstance(node.value, ast.Name)
                and import_aliases.get(node.value.id) == "nethack_workspace"
                and node.attr not in NETHACK_WORKSPACE_EXPORTS
            ):
                _fail(relative, f"unsupported nethack_workspace attribute: {node.attr}")


def _parse_skill_frontmatter(path: Path, *, slug: str) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeError as exc:
        raise NetHackV3ProtocolError(f"{path}: skill is not UTF-8") from exc
    lines = text.splitlines()
    if len(lines) < 4 or lines[0].strip() != "---":
        _fail(str(path), "SKILL.md requires YAML frontmatter")
    try:
        end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == "---")
    except StopIteration as exc:
        raise NetHackV3ProtocolError(f"{path}: unterminated skill frontmatter") from exc
    metadata: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            _fail(str(path), "skill frontmatter must contain scalar key/value pairs")
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip().strip("\"'")
        if key in metadata:
            _fail(str(path), f"duplicate frontmatter key: {key}")
        metadata[key] = value
    if set(metadata) != {"name", "description"}:
        _fail(str(path), "skill frontmatter must contain only name and description")
    if metadata["name"] != slug:
        _fail(str(path), "skill name must match its directory")
    _string(metadata["description"], location=f"{path}:description", maximum=1024)
    body = "\n".join(lines[end + 1:]).strip()
    if not body:
        _fail(str(path), "skill instructions must be nonempty")
    for line in lines[end + 1:]:
        if line.lstrip().startswith("!"):
            _fail(str(path), "dynamic skill shell directives are forbidden")
    return metadata


def validate_native_skills(
    inventory: Path, *, transport: str | None = None,
) -> dict[str, dict[str, Any]]:
    relative_root = (
        _direct_native_root(transport)
        if transport is not None else PurePosixPath(NATIVE_SKILLS_DIRECTORY)
    )
    root = inventory.joinpath(*relative_root.parts)
    if not root.exists():
        return {}
    if root.is_symlink() or not root.is_dir():
        _fail(relative_root.as_posix(), "must be a regular directory")
    result: dict[str, dict[str, Any]] = {}
    total = 0
    for skill in sorted(root.iterdir()):
        if skill.is_symlink() or not skill.is_dir():
            _fail(str(skill), "skill entries must be regular directories")
        slug = skill.name
        if _SKILL_NAME.fullmatch(slug) is None or slug == "synced":
            _fail(str(skill), "invalid or reserved skill name")
        skill_manifest: dict[str, str] = {}
        for path in sorted(skill.rglob("*")):
            relative_parts = path.relative_to(skill).parts
            if path.is_symlink():
                _fail(str(path), "symlinks are forbidden")
            if path.is_dir():
                if len(relative_parts) == 1 and path.name not in ALLOWED_SKILL_SUBDIRECTORIES:
                    _fail(str(path), "unsupported skill directory")
                continue
            if not path.is_file() or path.stat().st_nlink != 1:
                _fail(str(path), "skill files must be unique regular files")
            relative = path.relative_to(skill).as_posix()
            if relative != "SKILL.md":
                if relative_parts[0] not in ALLOWED_SKILL_SUBDIRECTORIES:
                    _fail(str(path), "unsupported skill path")
                if path.suffix not in ALLOWED_SKILL_SUFFIXES:
                    _fail(str(path), "unsupported skill file type")
            if path.stat().st_size > MAX_SKILL_FILE_BYTES:
                _fail(str(path), "skill file exceeds size limit")
            total += path.stat().st_size
            skill_manifest[relative] = _sha256_file(path)
            if path.suffix == ".py":
                _validate_python(
                    path,
                    relative=f"{relative_root.as_posix()}/{slug}/{relative}",
                    inventory=inventory,
                    transport=transport,
                )
        if total > MAX_SKILL_TREE_BYTES:
            _fail(relative_root.as_posix(), "skill tree exceeds size limit")
        metadata = _parse_skill_frontmatter(skill / "SKILL.md", slug=slug)
        result[slug] = {"metadata": metadata, "manifest": skill_manifest}
    return result


def _validate_failures(value: Any, allowed_trajectory_ids: set[str] | None) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {"failures"}:
        _fail(FAILURES_PATH, "root must contain only failures")
    rows = value["failures"]
    if not isinstance(rows, list) or len(rows) > MAX_REGISTRY_ENTRIES:
        _fail(FAILURES_PATH, "failures must be a bounded list")
    seen: set[str] = set()
    validated: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        location = f"{FAILURES_PATH}.failures[{index}]"
        if not isinstance(row, dict):
            _fail(location, "must be an object")
        required = {
            "id", "summary", "stage", "root_cause", "status",
            "trajectory_ids", "artifact_ids",
        }
        allowed = required | {"merged_into"}
        if not required.issubset(row) or not set(row).issubset(allowed):
            _fail(location, "has missing or unknown fields")
        identifier = row["id"]
        if not isinstance(identifier, str) or _FAILURE_ID.fullmatch(identifier) is None:
            _fail(f"{location}.id", "must match F-0001")
        if identifier in seen:
            _fail(f"{location}.id", "duplicate failure ID")
        seen.add(identifier)
        stage = row["stage"]
        status = row["status"]
        if stage not in FAILURE_STAGES:
            _fail(f"{location}.stage", "invalid failure stage")
        if status not in FAILURE_STATUSES:
            _fail(f"{location}.status", "invalid failure status")
        trajectories = _string_list(
            row["trajectory_ids"], location=f"{location}.trajectory_ids",
        )
        if status == "active" and not trajectories:
            _fail(f"{location}.trajectory_ids", "active failures require evidence")
        if allowed_trajectory_ids is not None and not set(trajectories).issubset(
            allowed_trajectory_ids
        ):
            _fail(f"{location}.trajectory_ids", "contains unavailable evidence")
        artifacts = _string_list(row["artifact_ids"], location=f"{location}.artifact_ids")
        if any(_ARTIFACT_ID.fullmatch(item) is None for item in artifacts):
            _fail(f"{location}.artifact_ids", "contains an invalid artifact ID")
        merged_into = row.get("merged_into")
        if status == "merged":
            if not isinstance(merged_into, str) or _FAILURE_ID.fullmatch(merged_into) is None:
                _fail(f"{location}.merged_into", "merged failures require a target")
            if merged_into == identifier:
                _fail(f"{location}.merged_into", "cannot merge into itself")
        elif "merged_into" in row:
            _fail(f"{location}.merged_into", "is only valid for merged failures")
        validated.append({
            **row,
            "summary": _string(row["summary"], location=f"{location}.summary"),
            "root_cause": _string(row["root_cause"], location=f"{location}.root_cause"),
            "trajectory_ids": trajectories,
            "artifact_ids": artifacts,
        })
    if any(row.get("merged_into") not in seen for row in validated if row["status"] == "merged"):
        _fail(FAILURES_PATH, "merged failure target does not exist")
    return {"failures": validated}


def _validate_artifacts(value: Any, manifest: Mapping[str, str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {"artifacts"}:
        _fail(ARTIFACTS_PATH, "root must contain only artifacts")
    rows = value["artifacts"]
    if not isinstance(rows, list) or len(rows) > MAX_REGISTRY_ENTRIES:
        _fail(ARTIFACTS_PATH, "artifacts must be a bounded list")
    seen: set[str] = set()
    owners: dict[str, str] = {}
    entries: dict[str, str] = {}
    validated: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        location = f"{ARTIFACTS_PATH}.artifacts[{index}]"
        required = {
            "id", "kind", "description", "paths", "entrypoints",
            "failure_ids", "status",
        }
        if not isinstance(row, dict) or set(row) != required:
            _fail(location, "has missing or unknown fields")
        identifier = row["id"]
        if not isinstance(identifier, str) or _ARTIFACT_ID.fullmatch(identifier) is None:
            _fail(f"{location}.id", "must match A-0001")
        if identifier in seen:
            _fail(f"{location}.id", "duplicate artifact ID")
        seen.add(identifier)
        if row["kind"] not in ARTIFACT_KINDS:
            _fail(f"{location}.kind", "invalid artifact kind")
        if row["status"] not in ARTIFACT_STATUSES:
            _fail(f"{location}.status", "invalid artifact status")
        paths = [
            _safe_relative(item, location=f"{location}.paths")
            for item in _string_list(row["paths"], location=f"{location}.paths")
        ]
        entrypoints = _string_list(row["entrypoints"], location=f"{location}.entrypoints")
        failures = _string_list(row["failure_ids"], location=f"{location}.failure_ids")
        if any(_FAILURE_ID.fullmatch(item) is None for item in failures):
            _fail(f"{location}.failure_ids", "contains an invalid failure ID")
        if row["status"] == "active":
            if not failures:
                _fail(f"{location}.failure_ids", "active artifacts require a failure")
            for relative in paths:
                if relative not in manifest:
                    _fail(f"{location}.paths", f"active path does not exist: {relative}")
                if relative in {FAILURES_PATH, ARTIFACTS_PATH}:
                    _fail(f"{location}.paths", "registry files cannot be artifacts")
                previous = owners.setdefault(relative, identifier)
                if previous != identifier:
                    _fail(relative, f"has multiple active owners: {previous}, {identifier}")
            for entrypoint in entrypoints:
                match = _ENTRYPOINT.fullmatch(entrypoint)
                if match is None or match.group("path") not in paths:
                    _fail(f"{location}.entrypoints", "invalid or unowned entrypoint")
                entrypoint_path = PurePosixPath(match.group("path"))
                if "tests" in entrypoint_path.parts:
                    _fail(f"{location}.entrypoints", "test files cannot be entrypoints")
                if entrypoint_path.suffix != ".py":
                    _fail(f"{location}.entrypoints", "entrypoint path must be Python")
                if entrypoint in entries:
                    _fail(f"{location}.entrypoints", "duplicate active entrypoint")
                entries[entrypoint] = identifier
        elif paths or entrypoints:
            _fail(location, "retired artifacts cannot retain paths or entrypoints")
        validated.append({
            **row,
            "description": _string(row["description"], location=f"{location}.description"),
            "paths": paths, "entrypoints": entrypoints, "failure_ids": failures,
        })
    functional = {
        path for path in manifest
        if path not in {FAILURES_PATH, ARTIFACTS_PATH}
        and not path.startswith("meta/")
    }
    unowned = functional - set(owners)
    if unowned:
        _fail(ARTIFACTS_PATH, f"functional files lack an active owner: {sorted(unowned)}")
    return {"artifacts": validated, "owners": owners}


def _validate_entrypoint_definitions(
    root: Path, artifacts: Sequence[Mapping[str, Any]],
) -> None:
    """Require each declared entrypoint to name a top-level Python callable."""

    parsed: dict[str, set[str]] = {}
    for artifact in artifacts:
        if artifact.get("status") != "active":
            continue
        for entrypoint in artifact.get("entrypoints", []):
            match = _ENTRYPOINT.fullmatch(str(entrypoint))
            if match is None:
                _fail(ARTIFACTS_PATH, f"invalid entrypoint: {entrypoint}")
            relative = match.group("path")
            if not relative.endswith(".py"):
                _fail(ARTIFACTS_PATH, f"entrypoint is not Python: {entrypoint}")
            if relative not in parsed:
                try:
                    tree = ast.parse(
                        (root / relative).read_text(encoding="utf-8"),
                        filename=relative,
                    )
                except (OSError, UnicodeError, SyntaxError) as exc:
                    raise NetHackV3ProtocolError(
                        f"{relative}: entrypoint module cannot be parsed: {exc}"
                    ) from exc
                parsed[relative] = {
                    node.name for node in tree.body
                    if isinstance(
                        node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
                    )
                }
            if match.group("name") not in parsed[relative]:
                _fail(ARTIFACTS_PATH, f"entrypoint callable is absent: {entrypoint}")


def validate_final_inventory(
    inventory: Path | str,
    *,
    allowed_trajectory_ids: Iterable[str] | None = None,
    transport: str | None = None,
) -> dict[str, Any]:
    root = Path(inventory)
    manifest = _inventory_manifest(root)
    _validate_inventory_paths(manifest, transport=transport)
    failures = _validate_failures(
        _read_json(root / FAILURES_PATH, label=FAILURES_PATH),
        None if allowed_trajectory_ids is None else set(allowed_trajectory_ids),
    )
    artifacts = _validate_artifacts(
        _read_json(root / ARTIFACTS_PATH, label=ARTIFACTS_PATH), manifest,
    )
    failure_ids = {row["id"] for row in failures["failures"]}
    artifact_ids = {row["id"] for row in artifacts["artifacts"]}
    artifact_by_id = {row["id"]: row for row in artifacts["artifacts"]}
    failure_by_id = {row["id"]: row for row in failures["failures"]}
    for row in failures["failures"]:
        if not set(row["artifact_ids"]).issubset(artifact_ids):
            _fail(row["id"], "references an unknown artifact")
        for artifact_id in row["artifact_ids"]:
            if row["id"] not in artifact_by_id[artifact_id]["failure_ids"]:
                _fail(row["id"], f"link to {artifact_id} is not reciprocal")
    for row in artifacts["artifacts"]:
        if not set(row["failure_ids"]).issubset(failure_ids):
            _fail(row["id"], "references an unknown failure")
        for failure_id in row["failure_ids"]:
            if row["id"] not in failure_by_id[failure_id]["artifact_ids"]:
                _fail(row["id"], f"link to {failure_id} is not reciprocal")
    skills = validate_native_skills(root, transport=transport)
    for relative in manifest:
        if relative.endswith(".py"):
            _validate_python(
                root / relative, relative=relative, inventory=root,
                transport=transport,
            )
    _validate_entrypoint_definitions(root, artifacts["artifacts"])
    return {
        "manifest": manifest,
        "failures": failures["failures"],
        "artifacts": artifacts["artifacts"],
        "native_skills": skills,
    }


def validate_candidate_inventory(
    inventory: Path | str, *, transport: str | None = None,
) -> dict[str, Any]:
    """Validate candidate code and packaging without reconciling registries."""

    root = Path(inventory)
    manifest = _inventory_manifest(root)
    _validate_inventory_paths(manifest, transport=transport)
    if not (root / FAILURES_PATH).is_file() or not (root / ARTIFACTS_PATH).is_file():
        _fail("candidate inventory", "protected registries are missing")
    skills = validate_native_skills(root, transport=transport)
    for relative in manifest:
        if relative.endswith(".py"):
            _validate_python(
                root / relative, relative=relative, inventory=root,
                transport=transport,
            )
    return {"manifest": manifest, "native_skills": skills}


def validate_candidate_review(
    path: Path | str, *, allowed_trajectory_ids: Iterable[str],
) -> dict[str, Any]:
    value = _read_json(Path(path), label=CANDIDATE_REVIEW_PATH)
    required = {
        "proposal", "evidence_trajectory_ids", "changes", "critique",
        "final_decision",
    }
    if not isinstance(value, dict) or set(value) != required:
        _fail(CANDIDATE_REVIEW_PATH, "has missing or unknown fields")
    allowed = set(allowed_trajectory_ids)
    evidence = _string_list(
        value["evidence_trajectory_ids"], location="candidate_review.evidence_trajectory_ids",
    )
    if not set(evidence).issubset(allowed):
        _fail(CANDIDATE_REVIEW_PATH, "references unavailable evidence")
    changes = value["changes"]
    if not isinstance(changes, list) or len(changes) > 1024:
        _fail(CANDIDATE_REVIEW_PATH, "changes must be a bounded list")
    normalized_changes: list[dict[str, Any]] = []
    for index, change in enumerate(changes):
        location = f"candidate_review.changes[{index}]"
        if not isinstance(change, dict) or set(change) != {"paths", "intent"}:
            _fail(location, "must contain paths and intent")
        paths = [
            _safe_relative(item, location=f"{location}.paths")
            for item in _string_list(change["paths"], location=f"{location}.paths")
        ]
        if not paths:
            _fail(location, "must identify at least one path")
        normalized_changes.append({
            "paths": paths,
            "intent": _string(change["intent"], location=f"{location}.intent"),
        })
    return {
        "proposal": _string(value["proposal"], location="candidate_review.proposal", maximum=32768),
        "evidence_trajectory_ids": evidence,
        "changes": normalized_changes,
        "critique": _string(value["critique"], location="candidate_review.critique", maximum=32768),
        "final_decision": _string(value["final_decision"], location="candidate_review.final_decision", maximum=32768),
    }


def validate_consolidation_decision(
    path: Path | str,
    *,
    candidate_ids: Iterable[str],
) -> dict[str, Any]:
    value = _read_json(Path(path), label=CONSOLIDATION_DECISION_PATH)
    required = {
        "summary", "selected_candidate_ids", "rejected_candidate_ids",
        "newly_authored_work", "conflict_resolutions", "final_changes",
        "validation_notes",
    }
    if not isinstance(value, dict) or set(value) != required:
        _fail(CONSOLIDATION_DECISION_PATH, "has missing or unknown fields")
    expected = set(candidate_ids)
    selected = _string_list(
        value["selected_candidate_ids"],
        location="consolidation_decision.selected_candidate_ids",
    )
    rejected = _string_list(
        value["rejected_candidate_ids"],
        location="consolidation_decision.rejected_candidate_ids",
    )
    if set(selected).intersection(rejected) or set(selected) | set(rejected) != expected:
        _fail(CONSOLIDATION_DECISION_PATH, "must classify every candidate exactly once")
    resolutions = _string_list(
        value["conflict_resolutions"],
        location="consolidation_decision.conflict_resolutions",
    )
    changes = value["final_changes"]
    if not isinstance(changes, list) or len(changes) > 4096:
        _fail("consolidation_decision.final_changes", "must be a bounded list")
    normalized_changes: list[dict[str, Any]] = []
    for index, change in enumerate(changes):
        location = f"consolidation_decision.final_changes[{index}]"
        if not isinstance(change, dict) or set(change) != {"paths", "intent"}:
            _fail(location, "must contain paths and intent")
        paths = [
            _safe_relative(item, location=f"{location}.paths")
            for item in _string_list(change["paths"], location=f"{location}.paths")
        ]
        if not paths:
            _fail(location, "must identify at least one path")
        normalized_changes.append({
            "paths": paths,
            "intent": _string(change["intent"], location=f"{location}.intent"),
        })
    return {
        "summary": _string(value["summary"], location="consolidation_decision.summary", maximum=32768),
        "selected_candidate_ids": selected,
        "rejected_candidate_ids": rejected,
        "newly_authored_work": _string(
            value["newly_authored_work"],
            location="consolidation_decision.newly_authored_work",
            maximum=32768,
        ),
        "conflict_resolutions": resolutions,
        "final_changes": normalized_changes,
        "validation_notes": _string(
            value["validation_notes"],
            location="consolidation_decision.validation_notes",
            maximum=32768,
        ),
    }


def registry_hashes(inventory: Path | str) -> dict[str, str]:
    root = Path(inventory)
    return {
        relative: _sha256_file(root / relative)
        for relative in (FAILURES_PATH, ARTIFACTS_PATH)
        if (root / relative).is_file() and not (root / relative).is_symlink()
    }


def verify_registries_unchanged(
    inventory: Path | str, expected: Mapping[str, str],
) -> None:
    observed = registry_hashes(inventory)
    if dict(expected) != observed:
        _fail("candidate registries", "reflector modified a protected registry")


def _copy_regular_tree(source: Path, destination: Path) -> None:
    if source.is_symlink() or not source.is_dir():
        _fail(str(source), "source is not a safe directory")
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    for path in sorted(source.rglob("*")):
        if path.is_symlink():
            _fail(str(path), "source contains a symlink")
        relative = path.relative_to(source)
        target = destination / relative
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
        elif path.is_file() and path.stat().st_nlink == 1:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copy2(path, target)
        else:
            _fail(str(path), "source contains an unsafe file")


SOLVER_BASE_INSTRUCTIONS = """You are the persistent solver for one bounded NetHack Valkyrie episode. Interact with the real environment through the assigned NetHack MCP tools. Maximize raw NetHack score while surviving and progressing.

Learned strategy, memory, Python tools, action skills, and native skills are installed in this workspace. Use them when relevant. You may create temporary tools, skills, strategies, memory, or instructions for this trajectory. Temporary changes do not automatically persist.

Use only the environment state and tools made available to you. Host limits are authoritative.
"""


def materialize_native_workspace(
    inventory: Path | None,
    workspace: Path,
    *,
    transport: str,
    base_instructions: str = SOLVER_BASE_INSTRUCTIONS,
    project_inventory: bool = False,
    direct_native_inventory: bool = False,
) -> dict[str, Any]:
    """Project accepted artifacts into one game-local native CLI workspace."""

    if workspace.is_symlink() or not workspace.is_dir():
        _fail("workspace", "must be a safe existing directory")
    if transport not in {"codex", "claude"}:
        _fail("transport", "must be codex or claude")
    instructions_name = "AGENTS.md" if transport == "codex" else "CLAUDE.md"
    skill_destination = (
        workspace / ".agents" / "skills"
        if transport == "codex"
        else workspace / ".claude" / "skills"
    )
    skill_destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    learned = ""
    source_manifest: dict[str, str] = {}
    skill_records: dict[str, Any] = {}
    projected_paths: list[str] = []
    if inventory is not None:
        source_manifest = _inventory_manifest(inventory)
        skill_records = validate_native_skills(
            inventory, transport=transport if direct_native_inventory else None,
        )
        learned_path = inventory / instructions_name
        if learned_path.is_file() and not learned_path.is_symlink():
            learned = learned_path.read_text(encoding="utf-8").strip()
        source_skills = (
            inventory.joinpath(*_direct_native_root(transport).parts)
            if direct_native_inventory else inventory / NATIVE_SKILLS_DIRECTORY
        )
        if source_skills.is_dir():
            for slug in sorted(skill_records):
                _copy_regular_tree(source_skills / slug, skill_destination / slug)
                if project_inventory and direct_native_inventory:
                    shutil.rmtree(
                        skill_destination / slug / "tests", ignore_errors=True,
                    )
        if project_inventory:
            projected_directories = (
                DIRECT_NATIVE_TOP_LEVEL_DIRECTORIES - {"tests"}
                if direct_native_inventory else
                ALLOWED_TOP_LEVEL_DIRECTORIES - {NATIVE_SKILLS_DIRECTORY}
            )
            for name in sorted(
                projected_directories
            ):
                source = inventory / name
                if source.is_dir():
                    _copy_regular_tree(source, workspace / name)
                    for test_tree in sorted(
                        (workspace / name).rglob("tests"),
                        key=lambda item: len(item.parts), reverse=True,
                    ):
                        if test_tree.is_dir() and not test_tree.is_symlink():
                            shutil.rmtree(test_tree)
                    projected_paths.append(name)
    content = _string(
        base_instructions, location="base native instructions", maximum=32768,
    ).rstrip() + "\n"
    if learned:
        content += "\n# Learned Instructions\n\n" + learned + "\n"
    if len(content.encode("utf-8")) > MAX_INSTRUCTION_BYTES:
        _fail(instructions_name, "combined native instructions exceed 32 KiB")
    instruction_path = workspace / instructions_name
    if instruction_path.exists() or instruction_path.is_symlink():
        _fail(instructions_name, "workspace already contains native instructions")
    instruction_path.write_text(content, encoding="utf-8")
    os.chmod(instruction_path, 0o600)
    native_manifest = _inventory_manifest(
        workspace / (".agents" if transport == "codex" else ".claude")
    )
    native_manifest[instructions_name] = _sha256_file(instruction_path)
    projected_manifest: dict[str, str] = {}
    for name in projected_paths:
        for relative, digest in _inventory_manifest(workspace / name).items():
            projected_manifest[f"{name}/{relative}"] = digest
    return {
        "transport": transport,
        "instructions_path": instructions_name,
        "skills_path": (
            ".agents/skills" if transport == "codex" else ".claude/skills"
        ),
        "source_inventory_manifest_sha256": _sha256_bytes(
            _canonical_json(source_manifest).encode()
        ),
        "native_manifest": native_manifest,
        "native_manifest_sha256": _sha256_bytes(
            _canonical_json(native_manifest).encode()
        ),
        "skill_names": sorted(skill_records),
        "direct_native_inventory": direct_native_inventory,
        "project_inventory": project_inventory,
        "projected_paths": projected_paths,
        "projected_manifest": projected_manifest,
        "projected_manifest_sha256": _sha256_bytes(
            _canonical_json(projected_manifest).encode()
        ),
    }


def render_solver_prompt(
    *, wall_minutes: int, checkpoint: int, active_seconds_remaining: float | None = None,
) -> str:
    remaining = ""
    if active_seconds_remaining is not None:
        remaining = (
            f" This continued attempt has {max(0, int(active_seconds_remaining + 0.999))} "
            "seconds of active game time remaining."
        )
    return f"""Play this NetHack episode until termination or the active wall-time limit. Begin by observing and execute a legal game action promptly.

This is checkpoint {checkpoint}. Target at least 2,000 useful primitive actions unless the episode ends first. The hard ceiling is 10,000 primitive actions. Prefer bounded run_skill calls for safe repeated actions.

You may build temporary map trackers, exploration procedures, loop detectors, threat estimators, inventory classifiers, prayer-timing helpers, combat procedures, or other useful infrastructure. Continue while useful safe progress remains.

The cumulative active-game wall limit is {wall_minutes} minutes.{remaining} Every environment response reports current metrics and remaining limits."""


CANDIDATE_REVIEW_EXAMPLE = {
    "proposal": "Focused evidence-backed proposal.",
    "evidence_trajectory_ids": ["checkpoint_000_train_valkyrie_r3"],
    "changes": [{"paths": ["tools/map_tracker.py"], "intent": "Detect stalled exploration"}],
    "critique": "Regression and conflict review.",
    "final_decision": "Final candidate decision.",
}


def render_candidate_prompt() -> str:
    return f"""Improve the persistent NetHack solver using the gameplay evidence under /run/nethack-v3-workspace/feedback/games.

The current inventory is under /run/nethack-v3-workspace/inventory. Earlier inventories and score histories are available under /run/nethack-v3-workspace/feedback/registry_history. Use them when deciding what to preserve, revise, restore, combine, or retire.

You may create or modify Python tools, bounded action skills, native SKILL.md packages, strategies, memory, instructions, tests, and supporting references. Prefer reusable deterministic procedures over generic advice.

The files /run/nethack-v3-workspace/inventory/{FAILURES_PATH} and /run/nethack-v3-workspace/inventory/{ARTIFACTS_PATH} are read-only during this work. Do not edit, replace, rename, or delete them.

First inspect the evidence and write an initial proposal to /run/nethack-v3-workspace/{CANDIDATE_REVIEW_PATH}. Then critique it for unsupported conclusions, over-correction, regression risk, redundancy, contradictions, and failure to preserve demonstrated capabilities. Revise the candidate inventory as needed and complete the critique and final decision in that file.

The required JSON shape is:
{json.dumps(CANDIDATE_REVIEW_EXAMPLE, indent=2, sort_keys=True)}

Before finishing, run `python /run/nethack-v3-workspace/feedback/protocol/validate_candidate.py` and correct every reported artifact, Python, or native-skill error."""


FAILURES_EXAMPLE = {
    "failures": [{
        "id": "F-0001",
        "summary": "Agent repeatedly searches without finding unexplored exits.",
        "stage": "exploration",
        "root_cause": "No persistent map or progress-stall detection.",
        "status": "active",
        "trajectory_ids": ["checkpoint_000_train_valkyrie_r3"],
        "artifact_ids": ["A-0001"],
    }],
}
ARTIFACTS_EXAMPLE = {
    "artifacts": [{
        "id": "A-0001", "kind": "python_tool",
        "description": "Tracks explored cells and detects stalled exploration.",
        "paths": ["tools/map_tracker.py", "tests/test_map_tracker.py"],
        "entrypoints": ["tools/map_tracker.py:update_map"],
        "failure_ids": ["F-0001"], "status": "active",
    }],
}
CONSOLIDATION_DECISION_EXAMPLE = {
    "summary": "Integrated the strongest compatible exploration and safety changes.",
    "selected_candidate_ids": ["candidate_001", "candidate_003"],
    "rejected_candidate_ids": ["candidate_002", "candidate_004", "candidate_005"],
    "newly_authored_work": "Reconciled the two map-state representations.",
    "conflict_resolutions": ["Kept the champion prayer threshold."],
    "final_changes": [{
        "paths": ["tools/map_tracker.py"],
        "intent": "Track explored cells without repeated searches.",
    }],
    "validation_notes": "Protocol and clean-start checks passed.",
}


def schema_guide(*, transport: str | None = None) -> str:
    skill_root = (
        _direct_native_root(transport).as_posix()
        if transport is not None else NATIVE_SKILLS_DIRECTORY
    )
    runtime_imports = DIRECT_SAFE_IMPORTS if transport is not None else SAFE_IMPORTS
    test_imports = (
        DIRECT_TEST_ONLY_IMPORTS if transport is not None else TEST_ONLY_IMPORTS
    )
    skill_format = (
        "Every native `SKILL.md` must begin with exactly this scalar YAML "
        "frontmatter: `---`, `name: <slug>`, `description: <one-line text>`, "
        "`---`. The lowercase hyphenated name must match its directory; "
        "`synced` is reserved. No other frontmatter keys are accepted.\n"
        if transport is not None else ""
    )
    consolidation_section = (
        f"""\nWrite `{CONSOLIDATION_DECISION_PATH}` outside the inventory in this shape:\n\n"
        f"```json\n{json.dumps(CONSOLIDATION_DECISION_EXAMPLE, indent=2, sort_keys=True)}\n```\n"""
        if transport is None else ""
    )
    return f"""# NetHack persistent inventory registries

Read and write `{FAILURES_PATH}` in this shape:

```json
{json.dumps(FAILURES_EXAMPLE, indent=2, sort_keys=True)}
```

`stage` is one of: {', '.join(sorted(FAILURE_STAGES))}. `status` is active,
mitigated, or merged. A merged failure also has `merged_into`. Stable causes
retain stable IDs.

Read and write `{ARTIFACTS_PATH}` in this shape:

```json
{json.dumps(ARTIFACTS_EXAMPLE, indent=2, sort_keys=True)}
```

Artifact kind is one of: {', '.join(sorted(ARTIFACT_KINDS))}. Status is active
or retired. Every functional final inventory file has exactly one active owner.
An entrypoint is optional and is valid only for a top-level callable Python
function or class, in the exact form `owned/path.py:function_name`. Markdown, JSON, text, strategy,
memory, instruction, reference, and test artifacts use an empty `entrypoints`
list. Host-only tests under top-level `tests/` or a native skill's `tests/`
directory may import `{', '.join(sorted(test_imports))}` and owned local
modules. Those tests are never projected into actors; a `tests/` directory
nested under `tools/` remains runtime code. Runtime helpers may use
`{', '.join(sorted(runtime_imports))}`. Network
clients, NLE internals, dynamic imports, unsafe deserialization, and reflective
access to Python internals remain forbidden. Direct calls to
`{', '.join(sorted(FORBIDDEN_CALLS))}` are forbidden. Native skill packages
belong under `{skill_root}/<slug>/SKILL.md`.
{skill_format}{consolidation_section}
"""


def capabilities_guide(*, transport: str) -> str:
    skill_root = _direct_native_root(transport).as_posix()
    instruction_file = DIRECT_NATIVE_INSTRUCTION_FILES[transport]
    return f"""# NetHack persistent artifact capabilities

Use `{instruction_file}` for durable project instructions and
`{skill_root}/<slug>/SKILL.md` for agent-discoverable skills. Skills may contain
`scripts/`, `references/`, `assets/`, and `tests/`. Shared Python modules belong
under `tools/`; skills may import them normally, for example
`from tools.danger import assess_danger`, or invoke them with
`python3 -m tools.danger`.

Each `SKILL.md` must begin with exactly these scalar YAML fields (and no other
frontmatter keys):

```yaml
---
name: lowercase-hyphenated-slug
description: One-line description of when to use this skill.
---
```

The name must match the directory, and `synced` is reserved. Persistent files
may use only `.md`, `.json`, `.py`, or `.txt`; `scripts/`, `references/`,
`assets/`, and `tests/` are allowed only inside a native skill package.

Persisted runtime code must use the host-owned API instead of direct file I/O or
subprocesses:

```python
from nethack_workspace import read_text, write_text, append_text, run_nh
```

`read_text(relative_path)` reads documented workspace files. `write_text` and
`append_text` write only episode-local `memory/` or `scratch/` paths.
`run_nh(command)` invokes `./nh.sh` with exactly one `reset`, `stats`, or game
action argument and returns its text output. Paths must be normalized relative
paths; absolute paths, `..`, symlinks, and special files are rejected.
The complete public API is `WorkspaceAccessError`, `read_text`, `write_text`,
`append_text`, and `run_nh`; importing any other module name is forbidden.

Ordinary deterministic Python, classes, dataclasses, CLI entrypoints, and
inventory-local imports are allowed. Tests may additionally use `unittest`,
`pytest`, `tempfile`, `shutil`, and `importlib` inside the isolated test sandbox.
Runtime files may not import `io`, `os`, `pathlib`, `subprocess`, or `sys`.

The following are not allowed:

- Network access through HTTP clients, sockets, curl, wget, or equivalents.
- NLE, Gym, emulator or server internals, hidden observations, seeds, or
  unrevealed game state.
- Reading other games, actors, campaigns, model lineages, session logs,
  credentials, home configuration, `/proc`, or `/sys`.
- Absolute paths, path traversal, symlinks, or filesystem access outside the
  supplied workspace.
- Runtime `eval`, `exec`, `compile`, `__import__`, `importlib`, pickle execution,
  ctypes, or generated executable code.
- Runtime `open`, pathlib file reads/writes, arbitrary os filesystem operations,
  or arbitrary subprocess execution. Use `nethack_workspace` instead.
- `shell=True`, process spawning or signaling, multiprocessing, detached work,
  or background services.
- Modifying `nh.sh`, capability tokens, host limits, scoring, tracing,
  publication, validation, or runtime configuration.
- A second reset, agent hooks, plugins, MCP configuration, settings files,
  commands directories, or dynamic skill shell directives.
- Fabricated trajectories, evidence links, failures, artifacts, or test results.
"""


def render_consolidator_prompt(candidate_count: int = 5) -> str:
    if candidate_count <= 0:
        _fail("candidate_count", "must be positive")
    final_candidate = f"candidate_{candidate_count:03d}"
    return f"""Produce the strongest coherent persistent inventory from the supplied evidence and candidate work.

The writable final inventory, initialized from the current champion, is at /run/nethack-v3-workspace/inventory.

The immutable champion is at /run/nethack-v3-workspace/feedback/champion/inventory. Gameplay evidence is under /run/nethack-v3-workspace/feedback/games. Earlier inventories and score histories are under /run/nethack-v3-workspace/feedback/registry_history.

Reflection candidates are under /run/nethack-v3-workspace/feedback/candidates/candidate_001 through /run/nethack-v3-workspace/feedback/candidates/{final_candidate}. Every directory contains a validation_receipt.json. Only candidates that passed host validation also expose an inventory and candidate_review.json; never use content from an invalid candidate.

You may preserve the champion, adopt one candidate, combine compatible work from multiple candidates, or author a new integrated solution based on the evidence and candidate analyses.

Resolve overlapping or contradictory edits deliberately. Preserve demonstrated champion capabilities and stable identifiers where their meanings remain unchanged. Remove duplication and unsupported changes.

Read /run/nethack-v3-workspace/feedback/protocol/SCHEMA.md before editing the registries. Reconcile and write /run/nethack-v3-workspace/inventory/{FAILURES_PATH} and /run/nethack-v3-workspace/inventory/{ARTIFACTS_PATH} so they exactly describe the final integrated inventory.

Record the complete decision in /run/nethack-v3-workspace/{CONSOLIDATION_DECISION_PATH}. Run /run/nethack-v3-workspace/feedback/protocol/validate_final.py --inventory /run/nethack-v3-workspace/inventory and all executable tests before finishing. If no final inventory validates, retain the champion unchanged."""


def select_champion(
    incumbent: Mapping[str, Any] | None,
    challenger: Mapping[str, Any],
) -> dict[str, Any]:
    """Select by fixed-bank Train raw-score mean with stable tie behavior."""

    def score(record: Mapping[str, Any], label: str) -> float:
        value = record.get("train_raw_score_mean")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            _fail(label, "train_raw_score_mean must be numeric")
        return float(value)

    challenger_score = score(challenger, "challenger")
    if incumbent is None:
        return dict(challenger)
    incumbent_score = score(incumbent, "incumbent")
    return dict(challenger if challenger_score > incumbent_score else incumbent)


@dataclass(frozen=True)
class CandidateRegistryGuard:
    failures_sha256: str
    artifacts_sha256: str

    @classmethod
    def capture(cls, inventory: Path | str) -> "CandidateRegistryGuard":
        hashes = registry_hashes(inventory)
        if set(hashes) != {FAILURES_PATH, ARTIFACTS_PATH}:
            _fail("candidate registries", "both protected registries are required")
        return cls(hashes[FAILURES_PATH], hashes[ARTIFACTS_PATH])

    def verify(self, inventory: Path | str) -> None:
        verify_registries_unchanged(inventory, {
            FAILURES_PATH: self.failures_sha256,
            ARTIFACTS_PATH: self.artifacts_sha256,
        })


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    final = subparsers.add_parser("validate-final")
    final.add_argument("--inventory", type=Path, required=True)
    final.add_argument("--allowed-trajectories", type=Path)
    final.add_argument("--transport", choices=("codex", "claude"))
    candidate = subparsers.add_parser("validate-candidate")
    candidate.add_argument("--inventory", type=Path, required=True)
    candidate.add_argument("--transport", choices=("codex", "claude"))
    review = subparsers.add_parser("validate-candidate-review")
    review.add_argument("--review", type=Path, required=True)
    review.add_argument("--allowed-trajectories", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "validate-final":
        allowed = None
        if args.allowed_trajectories is not None:
            value = _read_json(args.allowed_trajectories, label="allowed trajectories")
            if not isinstance(value, list):
                _fail("allowed trajectories", "must be a list")
            allowed = _string_list(value, location="allowed trajectories")
        result = validate_final_inventory(
            args.inventory, allowed_trajectory_ids=allowed,
            transport=args.transport,
        )
    elif args.command == "validate-candidate":
        result = validate_candidate_inventory(
            args.inventory, transport=args.transport,
        )
    else:
        value = _read_json(args.allowed_trajectories, label="allowed trajectories")
        if not isinstance(value, list):
            _fail("allowed trajectories", "must be a list")
        result = validate_candidate_review(
            args.review,
            allowed_trajectory_ids=_string_list(value, location="allowed trajectories"),
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
