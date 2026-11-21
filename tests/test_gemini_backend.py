import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from nethack_llm.agent import run_agent
from nethack_llm.google_client import Gemini
from nethack_llm.sandbox import write_nh_client


def test_function_call_signature_and_id_survive_roundtrip(tmp_path):
    model = {
        "role": "model",
        "parts": [
            {
                "thoughtSignature": "opaque-signature",
                "functionCall": {
                    "name": "Bash",
                    "args": {"command": "pwd"},
                    "id": "call-7",
                },
            }
        ],
    }
    seen = []

    class Client:
        wait_seconds = 0
        usage = {}

        def generate(self, contents, tools, system, **kwargs):
            seen.append(json.loads(json.dumps(contents)))
            return (
                model
                if len(seen) == 1
                else {"role": "model", "parts": [{"text": "Done."}]}
            )

    class Sandbox:
        def run(self, command, timeout):
            assert command == "pwd"
            return {"exit_code": 0, "output": "/workspace\n"}

    result, contents = run_agent(
        Client(), Sandbox(), "reflect", "system", tmp_path, wall_seconds=30
    )
    assert result["reason"] == "agent_finished"
    assert seen[1][1] == model
    assert seen[1][2]["parts"][0]["functionResponse"]["id"] == "call-7"
    assert (
        json.loads((tmp_path / "conversation.json").read_text())["contents"] == contents
    )


def test_smoke_call_cap_does_not_become_a_production_default(tmp_path):
    class Client:
        wait_seconds = 0
        usage = {}

        def generate(self, *args):
            raise AssertionError("Must not dispatch beyond explicit smoke cap")

    result, _ = run_agent(
        Client(),
        None,
        "play",
        "system",
        tmp_path,
        wall_seconds=30,
        max_calls=0,
        actor=True,
    )
    assert result["reason"] == "smoke_model_call_limit"
    config = json.loads(
        (Path(__file__).parents[1] / "configs/paper_argon.json").read_text()
    )
    assert config["actor_model_call_limit"] is None
    assert config["reflection_model_call_limit"] is None
    assert config["max_primitive_actions"] == 50000
    assert config["game_wall_seconds"] == 7200
    assert config["final_checkpoint"] == 40 and config["games_per_checkpoint"] == 10


def test_google_usage_counts_thinking_once_and_never_logs_api_header(
    tmp_path, monkeypatch
):
    key = "test-only-not-a-real-provider-key"
    monkeypatch.setenv("GEMINI_API_KEY", key)
    monkeypatch.delenv("GEMINI_API_KEY_FILE", raising=False)
    raw = {
        "modelVersion": "gemini-4-argon",
        "candidates": [{"content": {"role": "model", "parts": [{"text": "ready"}]}}],
        "usageMetadata": {
            "promptTokenCount": 100,
            "cachedContentTokenCount": 80,
            "candidatesTokenCount": 10,
            "thoughtsTokenCount": 30,
            "totalTokenCount": 140,
        },
    }

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(raw).encode()

    client = Gemini("gemini-4-argon", tmp_path)
    with patch("urllib.request.urlopen", return_value=Response()) as request:
        client.generate([{"role": "user", "parts": [{"text": "hello"}]}], [], "system")
    assert client.usage["output_tokens"] == 40
    assert client.usage["thinking_tokens_already_in_output"] == 30
    assert (
        client.usage["prompt_tokens"] == 100
        and client.usage["cached_input_tokens"] == 80
    )
    for p in tmp_path.rglob("*.json"):
        assert key not in p.read_text()
    assert request.call_args.args[0].headers["X-goog-api-key"] == key


def test_nh_client_uses_only_per_game_socket(tmp_path):
    write_nh_client(tmp_path, "local-capability-only")
    text = (tmp_path / "nh.sh").read_text()
    compile(text, "nh.sh", "exec")
    assert "/run/nethack-game/game.sock" in text
    assert "generativelanguage" not in text
    assert "local-capability-only" in text


def test_entrypoint_import_supports_dataclass_future_annotations(tmp_path):
    tools = tmp_path / "inventory/tools"
    tools.mkdir(parents=True)
    (tools / "__init__.py").write_text("")
    (tools / "state.py").write_text(
        "from __future__ import annotations\nfrom dataclasses import dataclass\n@dataclass\nclass State:\n    depth: int\ndef parse():return State(1)\n"
    )
    script = Path(__file__).parents[1] / "nethack_llm/entrypoint_check.py"
    import os

    result = subprocess.run(
        [sys.executable, str(script), json.dumps(["tools/state.py:parse"])],
        cwd=tmp_path,
        env=dict(os.environ, PYTHONPATH=str(tmp_path / "inventory")),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_context_rollover_preserves_pairs_and_does_not_restart_game():
    from nethack_llm.context import compact

    history = [
        {"role": "user", "parts": [{"text": "Start with ./nh.sh reset"}]},
        {
            "role": "model",
            "parts": [
                {
                    "thoughtSignature": "opaque",
                    "functionCall": {
                        "name": "Bash",
                        "args": {"command": "./nh.sh east"},
                        "id": "x",
                    },
                }
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "name": "Bash",
                        "id": "x",
                        "response": {"output": "a" * 50000},
                    }
                }
            ],
        },
    ]
    result = compact(history, actor=True, game_started=True)
    assert result[1] == history[1]
    assert result[2]["parts"][0]["functionResponse"]["id"] == "x"
    assert "Do not reset" in result[0]["parts"][0]["text"]
    assert len(json.dumps(result)) < 250000
    assert (
        len(history[2]["parts"][0]["functionResponse"]["response"]["output"]) == 50000
    )
    unstarted = compact(history, actor=True, game_started=False)
    assert "Start with ./nh.sh reset" in unstarted[0]["parts"][0]["text"]


def test_timed_out_actor_tool_is_a_wall_outcome_and_does_not_dispatch_again(tmp_path):
    class Client:
        wait_seconds = 0
        usage = {}
        calls = 0

        def generate(self, *args, **kwargs):
            self.calls += 1
            assert self.calls == 1
            return {
                "role": "model",
                "parts": [
                    {"functionCall": {"name": "Bash", "args": {"command": "slow"}}}
                ],
            }

    class Sandbox:
        def run(self, *args, **kwargs):
            return {"exit_code": 124, "output": "partial", "sandbox_stopped": True}

    result, _ = run_agent(
        Client(), Sandbox(), "play", "system", tmp_path, wall_seconds=30, actor=True
    )
    assert result["reason"] == "wall_limit"
    assert result["model_calls"] == 1
    assert "partial" in (tmp_path / "events.jsonl").read_text()
