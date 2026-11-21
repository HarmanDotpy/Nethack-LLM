# NetHack-LLM

NetHack experiments in which a model plays fresh games, reflects on its own
trajectories, and passes an accepted library of tools, skills, strategies and
memory to the next checkpoint.

This repository extracts the latest NetHack v4 code from
[`HarmanDotpy/harness_scaling_laws`](https://github.com/HarmanDotpy/harness_scaling_laws/tree/nethack-v4-yippee-native-20260921)
at `132107ca3f875dec447985a04f3e00e58a0aab99`. It adds a portable Gemini Developer
API backend. Chess, Go, Hex, paper builds, old run data and cluster-specific
launch scripts are excluded. The original controller and v4 protocol,
verification and checkpoint modules remain available with source provenance.

**Start with [the complete Gemini guide](docs/RUNNING_GEMINI.md).** It explains
installation, paper settings, the short smoke test, production commands,
lineages, prompts, reflection validation, saved evidence, costs and recovery.

| Configuration | What it does |
|---|---|
| `configs/smoke_argon.json` | One shortened real Argon game, reflection, validation/publication and a next-actor inventory projection. Not a production learning result. |
| `configs/paper_argon.json` | Checkpoints 0–40, ten fresh seeded games/checkpoint, 50,000 primitive actions and two active hours/game, reflection after every batch except the final batch. |

The Gemini backend preserves the game/controller and persistent-inventory
contract. It replaces native Codex/Claude Code execution with an explicit
Gemini tool loop and Docker isolation. **It is a new agent backend, not an
assertion that Gemini reproduces the original models' native CLI behavior.**

## Quick start

Requires Linux, Python 3.10+, Git, Docker and access to the selected Gemini model.
No API key is committed or placed inside model tool containers.

```bash
git clone git@github.com:HarmanDotpy/Nethack-LLM.git
cd Nethack-LLM
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'

# Host networking is used only while downloading/building dependencies.
docker build --network host -f docker/agent.Dockerfile -t nethack-llm-agent:1 .
docker build --network host -f docker/game.Dockerfile -t nethack-llm-game:paper-nle2984b0a .

export GEMINI_API_KEY_FILE=/absolute/path/to/your/protected/google-key
python -m pytest -q
python -m nethack_llm.campaign --config configs/smoke_argon.json \
  --output "$HOME/nethack-runs/argon-smoke-001"
```

Use a new output directory. Preserve an unsuccessful smoke directory rather
than deleting it and silently replaying work. After checking the smoke evidence,
the full command is:

```bash
python -m nethack_llm.campaign --config configs/paper_argon.json \
  --output "$HOME/nethack-runs/argon-experience-lineage1"
```

**Do not use the smoke settings for paper results.** See
[the settings and smoke-test differences](docs/RUNNING_GEMINI.md#paper-settings).

## Layout

```text
assets/                 Frozen expert guide and its provenance
configs/                Explicit production and smoke configurations
docker/                 Separate pinned NLE and model-tool images
nethack_llm/
  campaign.py           Portable Gemini checkpoint and reflection orchestration
  agent.py              Gemini coding-agent conversation and tools
  google_client.py      Host-only API requests, responses, retries and token usage
  sandbox.py            Networkless tool containers and the public game client
  game_server.py        Single-thread NLE service behind a per-game Unix socket
  nethack_v4_*.py       Extracted original controller/native-agent/protocol code
  nethack_v3_protocol.py Original inventory/skills validation used by v4
  nethack_workspace.py  Bounded API for generated persistent Python tools
docs/                   Detailed operating instructions and provenance
tests/                  Extracted protocol tests and Gemini-backend tests
scripts/                Read-only reporting helpers
```

Local output directories, raw traces, API keys and virtual environments are
excluded from Git. Keep the complete run roots for later analysis; the summary
report alone is not a substitute for raw evidence.
