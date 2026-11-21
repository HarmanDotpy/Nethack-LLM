"""Portable Gemini NetHack checkpoints with isolated tools and native v4 rules."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import statistics
import subprocess
import time
import uuid
from .agent import run_agent
from .core import write_json
from .google_client import Gemini
from .sandbox import Sandbox, write_nh_client
from .nethack_v3_protocol import (
    initialize_registries,
    materialize_native_workspace,
    capabilities_guide,
    validate_final_inventory,
    validate_candidate_review,
)
from .nethack_v4_agent import base_instructions, solver_prompt, _interface_doc
from .nethack_v4_reflection import (
    _prompt,
    _write_protocol_bundle,
    reflector_instructions,
    REFLECTION_REVIEW_SCHEMA,
)

REPO = Path(__file__).resolve().parent.parent


def read(path):
    return json.loads(Path(path).read_text())


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def manifest(root):
    return {
        str(p.relative_to(root)): digest(p)
        for p in sorted(Path(root).rglob("*"))
        if p.is_file()
        and "__pycache__" not in p.parts
        and ".pytest_cache" not in p.parts
    }


def wait_file(path, seconds=90):
    end = time.monotonic() + seconds
    while not Path(path).exists():
        if time.monotonic() > end:
            raise RuntimeError("Timed out waiting for " + str(path))
        time.sleep(0.25)


def environment_finished(evidence, container):
    if (evidence / "environment_result.json").exists():
        return True
    state = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Running}}", container],
        capture_output=True,
        text=True,
    )
    if state.returncode or state.stdout.strip() != "true":
        raise RuntimeError(
            "NLE process stopped without a sealed environment result; preserve this attempt"
        )
    return False


def verify_game(folder, config, checkpoint, repetition):
    result = read(folder / "result.json")
    campaign = folder.parents[3]
    assert result["campaign_id"] == read(campaign / "provenance.json")["campaign_id"]
    assert (
        result["checkpoint"],
        result["repetition"],
        result["model"],
        result["smoke"],
    ) == (checkpoint, repetition, config["model"], config["smoke"])
    assert result["seed"] == config["base_seed"] + checkpoint * 10 + repetition
    assert all(digest(folder / p) == h for p, h in result["artifact_sha256"].items())
    env = read(folder / "evidence/environment_result.json")
    assert (result["metrics"], result["termination"]) == (
        env["metrics"],
        env["termination"],
    )
    assert env["primitive_action_limit"] == config["max_primitive_actions"]
    assert (
        0 <= result["metrics"]["primitive_actions"] <= config["max_primitive_actions"]
    )
    trace = [
        json.loads(line)
        for line in (folder / "evidence/game_trace.jsonl").read_text().splitlines()
    ]
    starts = [row for row in trace if row["type"] == "episode_start"]
    assert len(starts) <= 1
    if starts:
        assert starts[0]["seed_pair"] == [result["seed"], result["seed"]]
        assert starts[0]["character"] == "val-dwa-law-fem"
        assert starts[0]["environment"] == "NetHackChallenge-v0"
    else:
        # A repeated refusal to reset is a zero-score agent outcome in native
        # v4, not an infrastructure excuse to draw another game/seed.
        assert result["metrics"]["primitive_actions"] == 0
        assert result["termination"] in {
            "native_agent_repeated_clean_exit",
            "game_wall_time_limit",
            "smoke_cutoff",
        }
    steps = [row for row in trace if row["type"] == "primitive_action"]
    assert [row["index"] for row in steps] == list(range(1, len(steps) + 1))
    assert len(steps) == result["metrics"]["primitive_actions"]
    assert (
        max([0] + [int(row["status"]["score"]) for row in steps])
        == result["metrics"]["max_score"]
    )
    assert (
        max([1] + [int(row["status"]["depth"]) for row in steps])
        == result["metrics"]["max_depth"]
    )
    requests = [
        json.loads(line)
        for line in (folder / "evidence/nh_http_trace.jsonl").read_text().splitlines()
    ]
    assert sum(
        row["method"] == "POST" and row["path"] == "/reset" and row["status"] == 200
        for row in requests
    ) == len(starts)
    if not config["smoke"]:
        assert env["eligible_for_paper"]
    return result


def game(config, campaign, checkpoint, repetition, inventory):
    gid = f"checkpoint_{checkpoint:03d}_train_valkyrie_r{repetition}"
    folder = campaign / f"epochs/epoch_{checkpoint:03d}/games" / gid
    if (folder / "result.json").exists():
        return verify_game(folder, config, checkpoint, repetition)
    if folder.exists():
        raise RuntimeError(
            "Unsealed game exists; inspect without replay: " + str(folder)
        )
    folder.mkdir(parents=True)
    evidence, workspace, socketdir = [
        folder / n for n in ["evidence", "workspace", "socket"]
    ]
    for p in (evidence, workspace, socketdir):
        p.mkdir(mode=0o700)
    token = secrets.token_hex(32)
    (evidence / "capability.txt").write_text(token)
    materialize_native_workspace(
        inventory,
        workspace,
        transport="codex",
        base_instructions=base_instructions("codex"),
        project_inventory=True,
        direct_native_inventory=True,
    )
    (workspace / "memory").mkdir(exist_ok=True)
    if not (workspace / "memory/main.md").exists():
        (workspace / "memory/main.md").write_text("")
    for source, target in [
        (REPO / "assets/GAME.md", "GAME.md"),
        (REPO / "nethack_llm/nethack_workspace.py", "nethack_workspace.py"),
    ]:
        shutil.copy2(source, workspace / target)
    (workspace / "CAPABILITIES.md").write_text(capabilities_guide(transport="codex"))
    write_nh_client(workspace, token)
    name = "nethack-llm-game-" + uuid.uuid4().hex
    seed = config["base_seed"] + checkpoint * 10 + repetition
    write_json(
        folder / "launch.json",
        {
            "model": config["model"],
            "checkpoint": checkpoint,
            "repetition": repetition,
            "seed": seed,
            "inventory": manifest(inventory),
            "game_container": name,
            "config": config,
            "backend": "gemini-docker.v1",
        },
    )
    command = [
        "docker",
        "run",
        "-d",
        "--name",
        name,
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        "128",
        "--memory",
        "4g",
        "--cpus",
        "1",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=1g,mode=1777",
        "--mount",
        f"type=bind,src={evidence},dst=/evidence",
        "--mount",
        f"type=bind,src={socketdir},dst=/socket",
        config["game_image"],
        "--seed",
        str(seed),
        "--max-actions",
        str(config["max_primitive_actions"]),
        "--wall-seconds",
        str(config["game_wall_seconds"]),
        "--smoke-seconds",
        str(config.get("smoke_game_seconds", 300) if config["smoke"] else 0),
    ]
    try:
        subprocess.run(
            command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        wait_file(evidence / "ready.json")
        assert read(evidence / "ready.json")["nle_version"] == "0.9.0+2984b0a"
        (workspace / "INTERFACE.md").write_text(
            _interface_doc(read(evidence / "actions.json"))
        )
        client = Gemini(
            config["model"],
            folder / "wire",
            config["thinking_level"],
            config["max_output_tokens"],
            pause_file=evidence / "infrastructure_wait_seconds.json",
        )
        protected = [
            "nh.sh",
            "GAME.md",
            "INTERFACE.md",
            "CAPABILITIES.md",
            "nethack_workspace.py",
        ]
        with Sandbox(
            workspace,
            config["agent_image"],
            socketdir,
            [(workspace / n, "/workspace/" + n) for n in protected],
        ) as sandbox:
            agent, _ = run_agent(
                client,
                sandbox,
                solver_prompt("codex"),
                (workspace / "AGENTS.md").read_text(),
                folder / "actor",
                wall_seconds=config.get("smoke_game_seconds", 300)
                if config["smoke"]
                else config["game_wall_seconds"],
                max_calls=config["actor_model_call_limit"],
                actor=True,
                finished=lambda: environment_finished(evidence, name),
                on_turn=lambda calls: write_json(
                    evidence / "model_decisions.json", calls
                ),
                game_started=lambda: read(evidence / "state.json")["reset_count"] == 1,
            )
        if not (evidence / "environment_result.json").exists():
            marker = (
                "STOP_SMOKE"
                if config["smoke"]
                else (
                    "STOP_AGENT"
                    if agent["reason"] == "repeated_clean_exit"
                    else "STOP_WALL"
                    if agent["reason"] == "wall_limit"
                    else "STOP_ERROR"
                )
            )
            (evidence / marker).touch()
            wait_file(evidence / "environment_result.json")
        env = read(evidence / "environment_result.json")
        artifacts = [
            "evidence/environment_result.json",
            "evidence/game_trace.jsonl",
            "evidence/nh_http_trace.jsonl",
            "actor/conversation.json",
            "launch.json",
        ]
        write_json(
            folder / "result.json",
            {
                "schema": "nethack-llm-game.v1",
                "campaign_id": read(campaign / "provenance.json")["campaign_id"],
                "game_id": gid,
                "model": config["model"],
                "checkpoint": checkpoint,
                "repetition": repetition,
                "seed": seed,
                "smoke": config["smoke"],
                "metrics": env["metrics"],
                "termination": env["termination"],
                "agent": agent,
                "artifact_sha256": {p: digest(folder / p) for p in artifacts},
            },
        )
        return verify_game(folder, config, checkpoint, repetition)
    except BaseException as exc:
        write_json(
            folder / "FAILED.json",
            {
                "error_type": type(exc).__name__,
                "error": str(exc),
                "replay_authorized": False,
            },
        )
        raise
    finally:
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
        (folder / "game_server.log").write_text(logs.stdout + logs.stderr)
        subprocess.run(
            ["docker", "rm", "-f", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def validate_reflection(workspace, allowed, image, attempt):
    try:
        data = validate_final_inventory(
            workspace / "inventory", allowed_trajectory_ids=allowed, transport="codex"
        )
        review = read(workspace / "reflection_review.json")
        assert set(review) == set(REFLECTION_REVIEW_SCHEMA)
        assert (
            isinstance(review["validation_notes"], str)
            and review["validation_notes"].strip()
        )
        compat = workspace / ".review_compat.json"
        write_json(compat, {k: v for k, v in review.items() if k != "validation_notes"})
        validate_candidate_review(compat, allowed_trajectory_ids=allowed)
        compat.unlink()
    except Exception as exc:
        return [type(exc).__name__ + ": " + str(exc)]
    testspace = workspace.parent / f"validation_copy_{attempt:02d}"
    testspace.mkdir()
    shutil.copytree(workspace / "inventory", testspace / "inventory")
    shutil.copytree(workspace / "feedback/protocol", testspace / "feedback/protocol")
    errors = []
    with Sandbox(testspace, image) as sandbox:
        if list((testspace / "inventory").rglob("test_*.py")):
            result = sandbox.run(
                "NETHACK_WORKSPACE_ROOT=/workspace/inventory PYTHONPATH=/workspace/inventory:/workspace/feedback/protocol python3 -m pytest -q inventory/tests",
                timeout=180,
            )
            if result["exit_code"]:
                errors.append(result["output"])
        entries = [e for row in data["artifacts"] for e in row.get("entrypoints", [])]
        code = (REPO / "nethack_llm/entrypoint_check.py").read_text()
        import shlex

        result = sandbox.run(
            "PYTHONPATH=/workspace/inventory:/workspace/feedback/protocol python3 -c "
            + shlex.quote(code)
            + " "
            + shlex.quote(json.dumps(entries)),
            timeout=180,
        )
        if result["exit_code"]:
            errors.append(result["output"])
    return errors


def reflection(config, campaign, checkpoint, inventory, games, history):
    output = campaign / f"epochs/epoch_{checkpoint:03d}/reflection"
    if (output / "publication.json").exists():
        receipt = read(output / "publication.json")
        assert (
            receipt["campaign_id"] == read(campaign / "provenance.json")["campaign_id"]
        )
        assert (
            receipt["model"] == config["model"] and receipt["checkpoint"] == checkpoint
        )
        assert receipt["source_inventory_sha256"] == manifest(inventory)
        dest = campaign / f"checkpoints/checkpoint_{checkpoint:03d}/inventory"
        assert manifest(dest) == receipt["inventory_sha256"]
        return dest
    if output.exists():
        raise RuntimeError(
            "Unsealed reflection exists; inspect before resume: " + str(output)
        )
    workspace = output / "workspace"
    workspace.mkdir(parents=True)
    shutil.copytree(inventory, workspace / "inventory")
    for name in ["analysis", "scratch"]:
        (workspace / name).mkdir()
    (workspace / "AGENTS.md").write_text(reflector_instructions("codex"))
    feedback = workspace / "feedback"
    (feedback / "games").mkdir(parents=True)
    ids = []
    index = []
    for item in games:
        gid = item["game_id"]
        ids.append(gid)
        source = campaign / f"epochs/epoch_{checkpoint - 1:03d}/games" / gid
        shutil.copytree(
            source,
            feedback / "games" / gid,
            ignore=shutil.ignore_patterns("socket", "capability.txt"),
        )
        index.append(
            {
                "game_id": gid,
                "raw_path": "/workspace/feedback/games/" + gid,
                "result": item,
                "source_manifest_sha256": manifest(source),
            }
        )
    historydir = feedback / "registry_history"
    historydir.mkdir()
    for cp in range(checkpoint):
        shutil.copytree(
            campaign / f"checkpoints/checkpoint_{cp:03d}/inventory",
            historydir / f"checkpoint_{cp:03d}/inventory",
        )
        prior = campaign / f"epochs/epoch_{cp:03d}/summary.json"
        if prior.exists():
            shutil.copy2(prior, historydir / f"checkpoint_{cp:03d}/summary.json")
    for record in history:
        for row in record["games"]:
            if row["game_id"] not in ids:
                ids.append(row["game_id"])
    write_json(feedback / "games/game_index.json", index)
    write_json(feedback / "summary.json", history)
    best = max(history, key=lambda r: r["mean_score"])
    write_json(
        feedback / "score_best.json",
        {
            "checkpoint": best["checkpoint"],
            "mean_score": best["mean_score"],
            "inventory": f"feedback/registry_history/checkpoint_{best['checkpoint']:03d}/inventory",
        },
    )
    _write_protocol_bundle(
        feedback / "protocol",
        workspace_view=Path("/workspace"),
        allowed_trajectory_ids=ids,
        transport="codex",
    )
    prompt = _prompt(Path("/workspace"), "codex")
    if config["smoke"]:
        prompt = (
            "This is an integration smoke test, not a production learning result.\n"
            + prompt.replace(
                "the ten gameplay trajectories",
                "the one shortened smoke-test gameplay trajectory",
            )
        )
    (output / "prompt.txt").write_text(prompt)
    client = Gemini(
        config["model"],
        output / "wire",
        config["thinking_level"],
        config["max_output_tokens"],
    )
    contents = None
    accepted = False
    errors = []
    for attempt in range(1, config["max_reflection_attempts"] + 1):
        if attempt > 1:
            prompt = (
                "Host validation rejected this candidate. Repair the smallest set of files, reconcile the registries and reflection_review.json, and validate again.\n"
                + json.dumps(errors)
            )
        with Sandbox(
            workspace,
            config["agent_image"],
            readonly=[(feedback, "/workspace/feedback")],
        ) as sandbox:
            result, contents = run_agent(
                client,
                sandbox,
                prompt,
                (workspace / "AGENTS.md").read_text(),
                output / f"attempt_{attempt:03d}",
                wall_seconds=config["reflection_wall_seconds"],
                max_calls=config["reflection_model_call_limit"],
                history=contents,
            )
        shutil.copytree(workspace / "inventory", output / f"candidate_{attempt:03d}")
        errors = validate_reflection(workspace, ids, config["agent_image"], attempt)
        write_json(
            output / f"validation_{attempt:03d}.json",
            {"errors": errors, "accepted": not errors},
        )
        if not errors:
            accepted = True
            break
    destination = campaign / f"checkpoints/checkpoint_{checkpoint:03d}/inventory"
    stage = destination.parent / ".inventory.stage"
    stage.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(workspace / "inventory" if accepted else inventory, stage)
    os.replace(stage, destination)
    write_json(
        output / "publication.json",
        {
            "checkpoint": checkpoint,
            "campaign_id": read(campaign / "provenance.json")["campaign_id"],
            "model": config["model"],
            "accepted": accepted,
            "rolled_back": not accepted,
            "attempts": attempt,
            "inventory_sha256": manifest(destination),
            "usage": client.usage,
            "smoke": config["smoke"],
            "source_inventory_sha256": manifest(inventory),
        },
    )
    return destination


def run(config, root):
    import sys

    if sys.flags.optimize:
        raise RuntimeError(
            "Optimized Python disables provenance assertions; do not use -O"
        )
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".run.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (root / "config.json").exists():
            assert read(root / "config.json") == config
        else:
            assert not [p for p in root.iterdir() if p.name != ".run.lock"]
            write_json(root / "config.json", config)
            images = {
                key: json.loads(
                    subprocess.check_output(
                        ["docker", "image", "inspect", config[key]], text=True
                    )
                )[0]["Id"]
                for key in ["game_image", "agent_image"]
            }
            write_json(
                root / "provenance.json",
                {
                    "images": images,
                    "campaign_id": uuid.uuid4().hex,
                    "source_sha256": manifest(REPO / "nethack_llm"),
                    "guide_sha256": digest(REPO / "assets/GAME.md"),
                    "config_sha256": digest(root / "config.json"),
                },
            )
        provenance = read(root / "provenance.json")
        assert provenance["guide_sha256"] == digest(REPO / "assets/GAME.md")
        assert provenance["config_sha256"] == digest(root / "config.json")
        assert provenance["source_sha256"] == manifest(REPO / "nethack_llm"), (
            "Source changed; preserve this run and create a new root"
        )
        for key, image in provenance["images"].items():
            assert (
                subprocess.check_output(
                    ["docker", "image", "inspect", "--format", "{{.Id}}", config[key]],
                    text=True,
                ).strip()
                == image
            )
        inventory = root / "checkpoints/checkpoint_000/inventory"
        if not inventory.exists():
            inventory.mkdir(parents=True)
            initialize_registries(inventory)
        history = []
        for checkpoint in range(config["final_checkpoint"] + 1):
            write_json(
                root / "status.json", {"state": "evaluating", "checkpoint": checkpoint}
            )
            with ThreadPoolExecutor(max_workers=config["game_concurrency"]) as pool:
                futures = [
                    pool.submit(game, config, root, checkpoint, r, inventory)
                    for r in range(config["games_per_checkpoint"])
                ]
                games = sorted(
                    [f.result() for f in as_completed(futures)],
                    key=lambda r: r["repetition"],
                )
            scores = [r["metrics"]["max_score"] for r in games]
            summary = {
                "checkpoint": checkpoint,
                "games": games,
                "mean_score": statistics.mean(scores),
                "median_score": statistics.median(scores),
                "max_score": max(scores),
                "mean_depth": statistics.mean(r["metrics"]["max_depth"] for r in games),
                "max_depth": max(r["metrics"]["max_depth"] for r in games),
                "smoke": config["smoke"],
            }
            history.append(summary)
            write_json(root / f"epochs/epoch_{checkpoint:03d}/summary.json", summary)
            if checkpoint == config["final_checkpoint"]:
                break
            write_json(
                root / "status.json",
                {"state": "reflecting", "checkpoint": checkpoint + 1},
            )
            inventory = reflection(
                config, root, checkpoint + 1, inventory, games, history
            )
            if config["smoke"]:
                projection = root / "smoke_next_actor_projection"
                proof = root / "smoke_projection_manifest.json"
                if projection.exists():
                    assert manifest(projection) == read(proof)
                else:
                    projection.mkdir()
                    materialize_native_workspace(
                        inventory,
                        projection,
                        transport="codex",
                        base_instructions=base_instructions("codex"),
                        project_inventory=True,
                        direct_native_inventory=True,
                    )
                    write_json(proof, manifest(projection))
                break
        write_json(
            root / "status.json",
            {
                "state": "complete",
                "checkpoint": 1 if config["smoke"] else config["final_checkpoint"],
                "smoke": config["smoke"],
                "production_complete": not config["smoke"],
            },
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    config = read(args.config)
    assert config["games_per_checkpoint"] in range(1, 11)
    assert (
        config["max_primitive_actions"] == 50000 and config["game_wall_seconds"] == 7200
    )
    if not config["smoke"]:
        assert config["games_per_checkpoint"] == 10 and config["final_checkpoint"] == 40
        assert (
            config["actor_model_call_limit"] is None
            and config["reflection_model_call_limit"] is None
        )
        assert (
            config["reflection_wall_seconds"] == 5400
            and config["max_reflection_attempts"] == 7
        )
    run(config, args.output)


if __name__ == "__main__":
    main()
