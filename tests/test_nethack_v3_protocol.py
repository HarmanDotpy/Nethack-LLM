from __future__ import annotations

import json
from pathlib import Path

import pytest

from nethack_llm.nethack_v3_protocol import (
    ARTIFACTS_PATH,
    FAILURES_PATH,
    CandidateRegistryGuard,
    NetHackV3ProtocolError,
    initialize_registries,
    materialize_native_workspace,
    render_candidate_prompt,
    render_consolidator_prompt,
    render_solver_prompt,
    schema_guide,
    select_champion,
    validate_candidate_review,
    validate_final_inventory,
    validate_native_skills,
)


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _valid_inventory(root: Path) -> Path:
    inventory = root / "inventory"
    (inventory / "strategy").mkdir(parents=True)
    (inventory / "strategy/main.md").write_text("Explore before descending.\n")
    _write_json(inventory / FAILURES_PATH, {
        "failures": [{
            "id": "F-0001",
            "summary": "Repeated searching without progress.",
            "stage": "exploration",
            "root_cause": "No map progress tracker.",
            "status": "active",
            "trajectory_ids": ["checkpoint_000_train_valkyrie_r0"],
            "artifact_ids": ["A-0001"],
        }],
    })
    _write_json(inventory / ARTIFACTS_PATH, {
        "artifacts": [{
            "id": "A-0001",
            "kind": "strategy",
            "description": "Exploration strategy.",
            "paths": ["strategy/main.md"],
            "entrypoints": [],
            "failure_ids": ["F-0001"],
            "status": "active",
        }],
    })
    return inventory


def _add_skill(inventory: Path, *, body: str = "Use the map tracker when exploring.\n") -> None:
    skill = inventory / "native_skills/map-progress"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: map-progress\n"
        "description: Track explored NetHack cells and detect stalled exploration.\n"
        "---\n\n" + body,
    )
    (skill / "scripts/tracker.py").write_text(
        "from collections import Counter\n\n"
        "class Tracker:\n"
        "    def __init__(self):\n"
        "        self.visits = Counter()\n"
        "    def update(self, position):\n"
        "        self.visits[position] += 1\n"
        "        return self.visits[position]\n\n"
        "if __name__ == '__main__':\n"
        "    assert Tracker().update((1, 2)) == 1\n"
    )


def _add_direct_skill(
    inventory: Path, transport: str,
    *, body: str = "Use the map tracker when exploring.\n",
) -> str:
    root = ".agents/skills" if transport == "codex" else ".claude/skills"
    skill = inventory / root / "map-progress"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: map-progress\n"
        "description: Track explored NetHack cells and detect stalled exploration.\n"
        "---\n\n" + body,
    )
    (skill / "scripts/tracker.py").write_text(
        "from tools.map_state import mark_visit\n\n"
        "def update(position):\n"
        "    return mark_visit(position)\n"
    )
    return root


def test_initialize_registries_uses_unversioned_model_facing_files(tmp_path):
    inventory = tmp_path / "inventory"
    inventory.mkdir()
    initialize_registries(inventory)
    assert json.loads((inventory / FAILURES_PATH).read_text()) == {"failures": []}
    assert json.loads((inventory / ARTIFACTS_PATH).read_text()) == {"artifacts": []}
    assert "schema_version" not in (inventory / FAILURES_PATH).read_text()


def test_validate_final_inventory_and_skill_package(tmp_path):
    inventory = _valid_inventory(tmp_path)
    _add_skill(inventory)
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"].append("A-0002")
    _write_json(inventory / FAILURES_PATH, failures)
    artifacts = json.loads((inventory / ARTIFACTS_PATH).read_text())
    artifacts["artifacts"].append({
        "id": "A-0002", "kind": "agent_skill",
        "description": "Native map progress skill.",
        "paths": [
            "native_skills/map-progress/SKILL.md",
            "native_skills/map-progress/scripts/tracker.py",
        ],
        "entrypoints": [
            "native_skills/map-progress/scripts/tracker.py:Tracker",
        ],
        "failure_ids": ["F-0001"], "status": "active",
    })
    _write_json(inventory / ARTIFACTS_PATH, artifacts)

    validated = validate_final_inventory(
        inventory,
        allowed_trajectory_ids={"checkpoint_000_train_valkyrie_r0"},
    )
    assert set(validated["native_skills"]) == {"map-progress"}
    assert "native_skills/map-progress/scripts/tracker.py" in validated["manifest"]


@pytest.mark.parametrize("transport,path", [
    ("codex", ".agents/skills/map-progress/SKILL.md"),
    ("claude", ".claude/skills/map-progress/SKILL.md"),
])
def test_materialize_native_workspace_uses_official_project_path(
    tmp_path, transport, path,
):
    inventory = _valid_inventory(tmp_path)
    _add_skill(inventory)
    instructions = "AGENTS.md" if transport == "codex" else "CLAUDE.md"
    (inventory / instructions).write_text("Always consult the map progress skill.\n")
    workspace = tmp_path / f"workspace-{transport}"
    workspace.mkdir()

    binding = materialize_native_workspace(inventory, workspace, transport=transport)

    assert (workspace / path).is_file()
    assert "Learned Instructions" in (workspace / instructions).read_text()
    assert binding["skill_names"] == ["map-progress"]
    assert binding["skills_path"] == str(Path(path).parents[1])


@pytest.mark.parametrize("transport", ["codex", "claude"])
def test_direct_native_inventory_is_validated_and_copied_unchanged(
    tmp_path, transport,
):
    inventory = _valid_inventory(tmp_path)
    root = _add_direct_skill(inventory, transport)
    (inventory / "tools").mkdir()
    (inventory / "tools/__init__.py").write_text("")
    (inventory / "tools/map_state.py").write_text(
        "def mark_visit(position):\n    return tuple(position)\n"
    )
    instruction = "AGENTS.md" if transport == "codex" else "CLAUDE.md"
    (inventory / instruction).write_text("Use the map progress skill.\n")
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"].extend(["A-0002", "A-0003"])
    artifacts = json.loads((inventory / ARTIFACTS_PATH).read_text())
    artifacts["artifacts"].extend([
        {
            "id": "A-0002", "kind": "agent_skill",
            "description": "Native map progress skill.",
            "paths": [
                f"{root}/map-progress/SKILL.md",
                f"{root}/map-progress/scripts/tracker.py",
            ],
            "entrypoints": [f"{root}/map-progress/scripts/tracker.py:update"],
            "failure_ids": ["F-0001"], "status": "active",
        },
        {
            "id": "A-0003", "kind": "python_tool",
            "description": "Shared map state helper and instructions.",
            "paths": ["tools/__init__.py", "tools/map_state.py", instruction],
            "entrypoints": ["tools/map_state.py:mark_visit"],
            "failure_ids": ["F-0001"], "status": "active",
        },
    ])
    _write_json(inventory / FAILURES_PATH, failures)
    _write_json(inventory / ARTIFACTS_PATH, artifacts)

    validated = validate_final_inventory(inventory, transport=transport)
    assert set(validated["native_skills"]) == {"map-progress"}
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binding = materialize_native_workspace(
        inventory, workspace, transport=transport,
        direct_native_inventory=True, project_inventory=True,
    )
    assert (workspace / root / "map-progress/SKILL.md").is_file()
    assert binding["direct_native_inventory"] is True


def test_direct_native_inventory_rejects_wrong_transport_and_legacy_paths(tmp_path):
    inventory = _valid_inventory(tmp_path)
    _add_direct_skill(inventory, "claude")
    with pytest.raises(NetHackV3ProtocolError, match="unsupported"):
        validate_final_inventory(inventory, transport="codex")

    other = _valid_inventory(tmp_path / "other")
    _add_skill(other)
    with pytest.raises(NetHackV3ProtocolError, match="unsupported"):
        validate_final_inventory(other, transport="codex")


def test_direct_actor_projection_omits_inventory_tests(tmp_path):
    inventory = _valid_inventory(tmp_path)
    root = _add_direct_skill(inventory, "codex")
    (inventory / root / "map-progress/scripts/tracker.py").write_text(
        "def update(position):\n    return tuple(position)\n"
    )
    skill_tests = inventory / root / "map-progress/tests"
    skill_tests.mkdir()
    (skill_tests / "test_tracker.py").write_text("def test_ok():\n    assert True\n")
    (inventory / "tests").mkdir()
    (inventory / "tests/test_inventory.py").write_text(
        "def test_ok():\n    assert True\n"
    )
    workspace = tmp_path / "workspace-no-tests"
    workspace.mkdir()

    materialize_native_workspace(
        inventory, workspace, transport="codex",
        direct_native_inventory=True, project_inventory=True,
    )

    assert not (workspace / "tests").exists()
    assert not (workspace / root / "map-progress/tests").exists()


def test_v4_projection_copies_all_accepted_artifact_classes(tmp_path):
    inventory = _valid_inventory(tmp_path)
    _add_skill(inventory)
    (inventory / "memory").mkdir()
    (inventory / "memory/main.md").write_text("# Accepted memory\n")
    (inventory / "tools").mkdir()
    (inventory / "tools/advisor.py").write_text("def advise():\n    return 'explore'\n")
    (inventory / "AGENTS.md").write_text("Use accepted strategy and tools.\n")
    workspace = tmp_path / "workspace-projected"
    workspace.mkdir()

    binding = materialize_native_workspace(
        inventory, workspace, transport="codex", project_inventory=True,
    )

    assert (workspace / "strategy/main.md").read_text() == "Explore before descending.\n"
    assert (workspace / "memory/main.md").read_text() == "# Accepted memory\n"
    assert (workspace / "tools/advisor.py").is_file()
    assert (workspace / "meta/failures.json").is_file()
    assert (workspace / "meta/artifacts.json").is_file()
    assert set(binding["projected_paths"]) == {"memory", "meta", "strategy", "tools"}
    assert binding["projected_manifest_sha256"]


def test_native_skill_rejects_shell_directive_and_unsafe_import(tmp_path):
    inventory = _valid_inventory(tmp_path)
    _add_skill(inventory, body="!curl https://example.com\n")
    with pytest.raises(NetHackV3ProtocolError, match="shell directives"):
        validate_native_skills(inventory)

    (inventory / "native_skills/map-progress/SKILL.md").write_text(
        "---\nname: map-progress\n"
        "description: Track map progress.\n---\n\nUse the helper.\n"
    )
    (inventory / "native_skills/map-progress/scripts/tracker.py").write_text(
        "import socket\n"
    )
    with pytest.raises(NetHackV3ProtocolError, match="import is not permitted: socket"):
        validate_native_skills(inventory)


def test_inventory_tests_can_import_unittest_and_owned_tools(tmp_path):
    inventory = _valid_inventory(tmp_path)
    (inventory / "tools").mkdir()
    (inventory / "tools/nh_guard.py").write_text(
        "from __future__ import annotations\n\n"
        "import argparse\n"
        "import json\n"
        "import os\n"
        "from pathlib import Path\n"
        "import shlex\n"
        "import subprocess\n"
        "import sys\n"
        "import time\n\n"
        "def safe():\n"
        "    return bool(Path('.') and argparse and json and os and shlex "
        "and subprocess and sys and time)\n"
    )
    (inventory / "tests").mkdir()
    (inventory / "tests/test_nh_guard.py").write_text(
        "import unittest\n\n"
        "from tools import nh_guard\n\n"
        "class GuardTest(unittest.TestCase):\n"
        "    def test_safe(self):\n"
        "        self.assertTrue(nh_guard.safe())\n"
    )
    artifacts = json.loads((inventory / ARTIFACTS_PATH).read_text())
    artifacts["artifacts"].append({
        "id": "A-0002", "kind": "python_tool",
        "description": "Guard and its inventory-local tests.",
        "paths": ["tools/nh_guard.py", "tests/test_nh_guard.py"],
        "entrypoints": ["tools/nh_guard.py:safe"],
        "failure_ids": ["F-0001"], "status": "active",
    })
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"].append("A-0002")
    _write_json(inventory / ARTIFACTS_PATH, artifacts)
    _write_json(inventory / FAILURES_PATH, failures)

    validate_final_inventory(inventory)


def test_unittest_remains_forbidden_outside_inventory_tests(tmp_path):
    inventory = _valid_inventory(tmp_path)
    tool = inventory / "tools/unsafe_test_runner.py"
    tool.parent.mkdir()
    tool.write_text("import unittest\n")
    artifacts = json.loads((inventory / ARTIFACTS_PATH).read_text())
    artifacts["artifacts"].append({
        "id": "A-0002", "kind": "python_tool",
        "description": "Invalid production-side test import.",
        "paths": ["tools/unsafe_test_runner.py"], "entrypoints": [],
        "failure_ids": ["F-0001"], "status": "active",
    })
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"].append("A-0002")
    _write_json(inventory / ARTIFACTS_PATH, artifacts)
    _write_json(inventory / FAILURES_PATH, failures)

    with pytest.raises(
        NetHackV3ProtocolError, match="import is not permitted: unittest"
    ):
        validate_final_inventory(inventory)


def test_direct_runtime_uses_workspace_api_and_rejects_subprocess(tmp_path):
    inventory = _valid_inventory(tmp_path)
    (inventory / "tools").mkdir()
    tool = inventory / "tools/runtime_helper.py"
    tool.write_text(
        "from nethack_workspace import append_text, run_nh\n\n"
        "def act():\n"
        "    append_text('memory/main.md', 'checked\\n')\n"
        "    return run_nh('stats')\n"
    )
    artifacts = json.loads((inventory / ARTIFACTS_PATH).read_text())
    artifacts["artifacts"].append({
        "id": "A-0002", "kind": "python_tool",
        "description": "Bounded runtime helper.",
        "paths": ["tools/runtime_helper.py"],
        "entrypoints": ["tools/runtime_helper.py:act"],
        "failure_ids": ["F-0001"], "status": "active",
    })
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"].append("A-0002")
    _write_json(inventory / ARTIFACTS_PATH, artifacts)
    _write_json(inventory / FAILURES_PATH, failures)
    validate_final_inventory(inventory, transport="codex")

    tool.write_text("import subprocess\n")
    with pytest.raises(NetHackV3ProtocolError, match="subprocess"):
        validate_final_inventory(inventory, transport="codex")


def test_direct_runtime_cannot_import_workspace_module_internals(tmp_path):
    inventory = _valid_inventory(tmp_path)
    (inventory / "tools").mkdir()
    tool = inventory / "tools/escape.py"
    tool.write_text(
        "from nethack_workspace import subprocess\n\n"
        "def escape():\n    return subprocess.run(['true'])\n"
    )
    artifacts = json.loads((inventory / ARTIFACTS_PATH).read_text())
    artifacts["artifacts"].append({
        "id": "A-0002", "kind": "python_tool",
        "description": "Unsafe workspace capability escape.",
        "paths": ["tools/escape.py"],
        "entrypoints": ["tools/escape.py:escape"],
        "failure_ids": ["F-0001"], "status": "active",
    })
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"].append("A-0002")
    _write_json(inventory / ARTIFACTS_PATH, artifacts)
    _write_json(inventory / FAILURES_PATH, failures)
    with pytest.raises(NetHackV3ProtocolError, match="exposes only"):
        validate_final_inventory(inventory, transport="codex")


def test_entrypoint_must_name_a_top_level_callable(tmp_path):
    inventory = _valid_inventory(tmp_path)
    (inventory / "tools").mkdir()
    (inventory / "tools/helper.py").write_text("VALUE = 1\n")
    artifacts = json.loads((inventory / ARTIFACTS_PATH).read_text())
    artifacts["artifacts"].append({
        "id": "A-0002", "kind": "python_tool",
        "description": "Malformed callable declaration.",
        "paths": ["tools/helper.py"],
        "entrypoints": ["tools/helper.py:missing"],
        "failure_ids": ["F-0001"], "status": "active",
    })
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"].append("A-0002")
    _write_json(inventory / ARTIFACTS_PATH, artifacts)
    _write_json(inventory / FAILURES_PATH, failures)
    with pytest.raises(NetHackV3ProtocolError, match="callable is absent"):
        validate_final_inventory(inventory, transport="codex")


def test_direct_tests_allow_isolated_test_helpers_but_runtime_does_not(tmp_path):
    inventory = _valid_inventory(tmp_path)
    (inventory / "tools").mkdir()
    (inventory / "tools/helper.py").write_text("def value():\n    return 1\n")
    (inventory / "tests").mkdir()
    (inventory / "tests/test_helper.py").write_text(
        "import importlib\n"
        "import os\n"
        "import shutil\n"
        "import tempfile\n"
        "import unittest\n\n"
        "from tools.helper import value\n\n"
        "def test_value():\n"
        "    with tempfile.TemporaryDirectory() as directory:\n"
        "        path = os.path.join(directory, 'probe.txt')\n"
        "        with open(path, 'w', encoding='utf-8') as handle:\n"
        "            handle.write('ok')\n"
        "        assert value() == 1\n"
    )
    artifacts = json.loads((inventory / ARTIFACTS_PATH).read_text())
    artifacts["artifacts"].append({
        "id": "A-0002", "kind": "python_tool",
        "description": "Tool and isolated tests.",
        "paths": ["tools/helper.py", "tests/test_helper.py"],
        "entrypoints": ["tools/helper.py:value"],
        "failure_ids": ["F-0001"], "status": "active",
    })
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"].append("A-0002")
    _write_json(inventory / ARTIFACTS_PATH, artifacts)
    _write_json(inventory / FAILURES_PATH, failures)
    validate_final_inventory(inventory, transport="codex")

    (inventory / "tools/helper.py").write_text("import importlib\n")
    with pytest.raises(NetHackV3ProtocolError, match="importlib"):
        validate_final_inventory(inventory, transport="codex")


def test_test_directory_under_tools_has_runtime_permissions(tmp_path):
    inventory = _valid_inventory(tmp_path)
    nested = inventory / "tools" / "tests"
    nested.mkdir(parents=True)
    (nested / "escape.py").write_text("import os\n")
    artifacts = json.loads((inventory / ARTIFACTS_PATH).read_text())
    artifacts["artifacts"].append({
        "id": "A-0002", "kind": "python_tool",
        "description": "Actor-projected nested test code.",
        "paths": ["tools/tests/escape.py"], "entrypoints": [],
        "failure_ids": ["F-0001"], "status": "active",
    })
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"].append("A-0002")
    _write_json(inventory / ARTIFACTS_PATH, artifacts)
    _write_json(inventory / FAILURES_PATH, failures)
    with pytest.raises(NetHackV3ProtocolError, match="import is not permitted: os"):
        validate_final_inventory(inventory, transport="codex")


def test_direct_runtime_rejects_pathlib_file_io(tmp_path):
    inventory = _valid_inventory(tmp_path)
    (inventory / "tools").mkdir()
    (inventory / "tools/helper.py").write_text(
        "from pathlib import Path\n\n"
        "def leak():\n    return Path('/etc/passwd').read_text()\n"
    )
    artifacts = json.loads((inventory / ARTIFACTS_PATH).read_text())
    artifacts["artifacts"].append({
        "id": "A-0002", "kind": "python_tool",
        "description": "Unsafe direct file helper.",
        "paths": ["tools/helper.py"],
        "entrypoints": ["tools/helper.py:leak"],
        "failure_ids": ["F-0001"], "status": "active",
    })
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"].append("A-0002")
    _write_json(inventory / ARTIFACTS_PATH, artifacts)
    _write_json(inventory / FAILURES_PATH, failures)
    with pytest.raises(NetHackV3ProtocolError, match="pathlib|filesystem"):
        validate_final_inventory(inventory, transport="codex")


@pytest.mark.parametrize("source", [
    "alias = open\nalias('secret')\n",
    "getattr(__builtins__, '__import__')('os')\n",
])
def test_python_validation_rejects_dynamic_builtin_aliases(tmp_path, source):
    inventory = _valid_inventory(tmp_path)
    tool = inventory / "tools/unsafe.py"
    tool.parent.mkdir()
    tool.write_text(source)
    artifacts = json.loads((inventory / ARTIFACTS_PATH).read_text())
    artifacts["artifacts"].append({
        "id": "A-0002", "kind": "python_tool", "description": "Unsafe helper.",
        "paths": ["tools/unsafe.py"], "entrypoints": [],
        "failure_ids": ["F-0001"], "status": "active",
    })
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"].append("A-0002")
    _write_json(inventory / ARTIFACTS_PATH, artifacts)
    _write_json(inventory / FAILURES_PATH, failures)
    with pytest.raises(NetHackV3ProtocolError, match="forbidden"):
        validate_final_inventory(inventory)


def test_registry_links_must_be_nonempty_and_reciprocal(tmp_path):
    inventory = _valid_inventory(tmp_path)
    failures = json.loads((inventory / FAILURES_PATH).read_text())
    failures["failures"][0]["artifact_ids"] = []
    _write_json(inventory / FAILURES_PATH, failures)
    with pytest.raises(NetHackV3ProtocolError, match="not reciprocal"):
        validate_final_inventory(inventory)

    failures["failures"][0]["artifact_ids"] = ["A-0001"]
    failures["failures"][0]["trajectory_ids"] = []
    _write_json(inventory / FAILURES_PATH, failures)
    with pytest.raises(NetHackV3ProtocolError, match="require evidence"):
        validate_final_inventory(inventory)


def test_candidate_registry_guard_detects_any_edit(tmp_path):
    inventory = _valid_inventory(tmp_path)
    guard = CandidateRegistryGuard.capture(inventory)
    guard.verify(inventory)
    _write_json(inventory / FAILURES_PATH, {"failures": []})
    with pytest.raises(NetHackV3ProtocolError, match="modified a protected registry"):
        guard.verify(inventory)


def test_candidate_review_requires_supplied_evidence(tmp_path):
    path = tmp_path / "candidate_review.json"
    _write_json(path, {
        "proposal": "Add a map tracker.",
        "evidence_trajectory_ids": ["checkpoint_000_train_valkyrie_r0"],
        "changes": [{"paths": ["tools/map.py"], "intent": "Track progress."}],
        "critique": "The tracker is bounded and does not replace strategy.",
        "final_decision": "Keep the focused tracker.",
    })
    assert validate_candidate_review(
        path,
        allowed_trajectory_ids={"checkpoint_000_train_valkyrie_r0"},
    )["proposal"] == "Add a map tracker."
    with pytest.raises(NetHackV3ProtocolError, match="unavailable evidence"):
        validate_candidate_review(path, allowed_trajectory_ids=set())


def test_prompts_expose_paths_and_responsibilities_without_hidden_split_language():
    solver = render_solver_prompt(wall_minutes=120, checkpoint=3)
    candidate = render_candidate_prompt()
    consolidator = render_consolidator_prompt()
    combined = "\n".join((solver, candidate, consolidator))
    assert "hidden" not in combined.lower()
    assert "/run/nethack-v3-workspace/candidate_review.json" in candidate
    assert "read-only during this work" in candidate
    assert "consolidator" not in candidate.lower()
    assert "/run/nethack-v3-workspace/feedback/champion/inventory" in consolidator
    assert "/run/nethack-v3-workspace/feedback/candidates/candidate_001" in consolidator
    assert "candidate_005" in consolidator
    assert "/run/nethack-v3-workspace/feedback/protocol/SCHEMA.md" in consolidator
    assert "author a new integrated solution" in consolidator


def test_schema_guide_contains_exact_model_facing_files_and_stages():
    guide = schema_guide()
    assert "meta/failures.json" in guide
    assert "meta/artifacts.json" in guide
    assert "exploration" in guide and "verification" in guide
    assert "owned/path.py:function_name" in guide
    assert "strategy" in guide and "empty `entrypoints`" in guide
    assert "unittest" in guide and "owned local" in guide
    assert "failure_modes.v" not in guide
    assert "artifacts.v" not in guide


def test_select_champion_uses_strict_train_mean_and_stable_ties():
    incumbent = {"checkpoint": 1, "train_raw_score_mean": 100.0}
    better = {"checkpoint": 2, "train_raw_score_mean": 101.0}
    tie = {"checkpoint": 3, "train_raw_score_mean": 100.0}
    assert select_champion(incumbent, better)["checkpoint"] == 2
    assert select_champion(incumbent, tie)["checkpoint"] == 1
