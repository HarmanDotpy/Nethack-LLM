# Running the NetHack paper setting with Gemini

## 1. Scope and provenance

The source is the latest `nethack-v4-yippee-native-20260921` branch of
`HarmanDotpy/harness_scaling_laws`, commit
`132107ca3f875dec447985a04f3e00e58a0aab99`.
`docs/upstream_provenance.json` records each extracted file's original hash and
its extracted hash. The original NetHack controller's action, observation,
role, seeding, crash-guard and score semantics are retained.

The old implementation ran native Codex and Claude Code processes on a cluster
with systemd and Bubblewrap. Gemini uses a new host-side Google API client and
isolated Docker tools. These are deliberate agent/runtime differences. Do not
describe the new backend as the original native coding agent with only its
model name changed.

The study orchestrator no longer depends on an old cluster's virtualenvs,
private prompt source, `/var/lib` release installation or systemd services.
The archived native v4 modules remain for provenance and native-backend work;
their old default paths are historical and are not the portable Gemini entrypoint.

## 2. Requirements

- Linux with a working Docker daemon; the invoking user must be permitted to
  build/run images and bind-mount their run directory.
- Host Python 3.10 or newer. Host Python does not need NLE, Gym or NumPy.
- Sufficient memory and disk for concurrent games and full raw traces. Tool
  containers allow eight CPUs and 24 GiB each; NLE containers are single-threaded
  and allow one CPU and 4 GiB. These are operational resource limits.
- Gemini Developer API access for the exact requested model ID.
- Internet on the host for the Google API and while building images. Runtime
  game, actor-tool and reflection-tool containers have `--network none`.

Put run roots under a filesystem visible to the Docker daemon, normally your
home/workspace. A process-local `/tmp` may be a different filesystem from the
daemon's `/tmp` on shared systems. Do not use such a directory for bind mounts.

## 3. Installation and pinned game build

```bash
git clone git@github.com:HarmanDotpy/Nethack-LLM.git
cd Nethack-LLM
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'

docker build --network host -f docker/agent.Dockerfile \
  -t nethack-llm-agent:1 .
docker build --network host -f docker/game.Dockerfile \
  -t nethack-llm-game:paper-nle2984b0a .
```

Use the editable/source-checkout installation: the entrypoint loads the frozen
guide from this checkout's `assets/`. Do not move only the installed package
away from its assets directory.

The game image builds
[`BALROG-ai/nle`](https://github.com/BALROG-ai/nle) at
`2984b0af0786180c8e79399d486022a5cbca0573`, requires NLE version
`0.9.0+2984b0a`, and uses Python 3.10, Gym 0.23.1 and NumPy 1.23.5. Do not replace
these with a current unpinned `pip install nle`, Gymnasium, or NumPy 2.
Warnings about old Gym are expected for this historical environment.

The native game library is recompiled on the new host/image. A source pin is
not a claim of a bit-identical shared library to the old cluster build.
Preserve image IDs, controller source hashes and the runtime backend manifest.
The Python base image, Debian repositories and compiler toolchain can change
on rebuild; preserve the tested image or distribute it by digest for a strictly
frozen repetition. A long campaign refuses a changed image ID on resume.

`--network host` is only a **build** option to fix package-download DNS on some
hosts. It is not used for any runtime model tool container.

## 4. Credentials

Store the Google key in a mode-0600 file outside the repository and all run
workspaces. Configure its path:

```bash
export GEMINI_API_KEY_FILE="$HOME/.config/nethack-llm/google-key"
chmod 600 "$GEMINI_API_KEY_FILE"
```

The file must already contain the key. Do not paste it into tracked configs,
README files, shell command arguments or logs. The host process reads it and
sends it in the API request header. Headers and key values are not logged.
The key is never mounted or passed to model tool/game containers. Environment
variables `GEMINI_API_KEY`/`GOOGLE_API_KEY` are fallbacks, but a protected file is
the preferred interface.

## Paper settings

Use `configs/paper_argon.json` as the production reference:

| Setting | Production value |
|---|---|
| Environment | `NetHackChallenge-v0`, pinned NLE `0.9.0+2984b0a` |
| Character | Lawful female dwarf Valkyrie, `val-dwa-law-fem` |
| Checkpoints | 0 through 40 inclusive |
| Games | Ten fresh games at every checkpoint, 410 games per lineage |
| Seed pair | Core and display seed both `base_seed + 10*checkpoint + repetition` |
| Primitive-action ceiling | 50,000 actual NLE actions/game |
| Active gameplay wall limit | 7,200 seconds/game |
| Separate actor model-call ceiling | None |
| Separate actor shell-call ceiling | None |
| Reflection | Same model, after all ten preceding games finish |
| Final boundary | Evaluate CP40 and finish; no unused CP41 reflection |
| Reflection wall budget | 90 minutes per candidate/repair response |
| Candidate attempts | One initial candidate and up to six repairs |
| Publication | First valid candidate; otherwise explicit unchanged-inventory rollback |
| Cross-game persistence | Only the accepted checkpoint inventory |
| Starting learned inventory | Empty failure/artifact registries, no learned tools or strategies |

Primitive actions include automatically dismissed prompts as counted by the
retained controller. A shell call can contain several `nh.sh` invocations, so
shell calls, provider calls, game turns and primitive actions are different
counts. The host enforces the primitive-action ceiling independently.

Explicit API retry backoff is infrastructure time rather than useful gameplay.
Do not shorten the two-hour limit to match the smoke test. Normal game death,
agent errors or low scores are outcomes; do not replay them to improve a curve.

The original NetHack publication used native coding agents. For the new Gemini
backend, `MEDIUM` thinking and 32,768 maximum output tokens per API generation
are explicit adapter settings aligned with our current Gemini experiments.
They are not a measured equivalence to Codex/Claude Code reasoning settings.
There is no total actor-token cap in the production config.

The portable backend rolls over conversation context when the last reported
prompt plus a conservative bound for newly appended text approaches 750k
tokens. The retained message envelope is bounded at 250k serialized ASCII
characters after rollover. It archives the full old context, keeps recent complete
tool exchanges with marked excerpts, and asks the agent to reread durable
memory/current state. It does not reset the game, create synthetic feedback or
make an extra model summarization call. This is an explicit backend difference
from native CLI compaction; preserve `context_rollover` events when comparing
model behavior. Tool results sent to the provider are capped at 65,536
characters, with truncation marked; the separate environment trace retains
every primitive transition.

Fresh games at checkpoint c supply performance at c and experience to the
reflection producing c+1. There is no separate board-game hard/OOD bank in this
NetHack setup. Do not accidentally import chess's 20-epoch or held-out-game
schedule into this experiment.

## 6. The shortened smoke test

```bash
python -m pytest -q
python -m nethack_llm.campaign --config configs/smoke_argon.json \
  --output "$HOME/nethack-runs/argon-smoke-001"
```

The smoke configuration deliberately differs:

- One real game, rather than ten games.
- At most 16 actor API calls and an early 300-second game cutoff. Natural
  termination can happen earlier. The underlying action limit is still 50k.
- One reflection boundary with at most 12 calls per response, a shorter
  600-second response budget and at most two candidate attempts.
- 8,192 maximum output tokens per generation.
- Reflection is explicitly told this is a shortened one-game integration test.
- It projects the resulting CP1 inventory into a fresh next-actor workspace;
  it does not run another paid game or claim CP1 evaluation results.

Every smoke result carries `smoke: true`; a completed smoke status has
`production_complete: false`. Its scores and library changes are not production
learning evidence. Never seed a production lineage with the smoke inventory.

Inspect, at minimum:

1. A real reset and actual `nh.sh` actions in the actor tool log and HTTP trace.
2. Durable primitive transitions in `evidence/game_trace.jsonl`.
3. The actor's exact requests, provider responses and tool results.
4. Reflection reading the **same game's** raw evidence, not another campaign.
5. Candidate snapshots, validation reports and accepted/rollback disposition.
6. The resulting `smoke_next_actor_projection/` and its instruction/skill files.
7. No API key or unrelated host files inside tool containers.

The live smoke outcome on the development host is recorded separately in
`docs/SMOKE_TEST_RESULTS.md` after execution. Offline tests alone do not prove
that a provider-backed game and reflection worked.

## 7. Full production commands

First confirm that the smoke completed and inspect its evidence. Choose a new
output directory for every independent lineage:

```bash
python -m nethack_llm.campaign --config configs/paper_argon.json \
  --output "$HOME/nethack-runs/argon-experience-lineage1"
```

For detached execution, keep the outer log outside the initially empty run root:

```bash
mkdir -p "$HOME/nethack-runs"
tmux new-session -d -s nethack-argon-l1 \
  "cd '$PWD' && '$PWD/.venv/bin/python' -u -m nethack_llm.campaign \
  --config configs/paper_argon.json \
  --output '$HOME/nethack-runs/argon-experience-lineage1' \
  > '$HOME/nethack-runs/argon-experience-lineage1.log' 2>&1"
```

The tmux session inherits `GEMINI_API_KEY_FILE` from the launching shell. Inspect
the output and container processes after launch; a tmux session alone is not
proof that games started. Each checkpoint can run all ten games concurrently;
models and independent lineages can run together within your host/API quotas.
A lineage cannot parallelize future checkpoints because c+1 depends on c's
reflection. Do not start duplicates of an active lineage.

For three lineages, use three new roots, each beginning at CP0. Do not copy a
learned inventory or provider conversation between them. Keep `base_seed` equal
when matching the same seed schedule across models/lineages; independent model
sampling and learned libraries are still separate. If changing seed cohorts,
make it an explicit recorded configuration rather than an undocumented retry.

## 8. Other Gemini models

Copy the production config, change only `model` and retain the remaining
scientific settings unless the intended experiment calls for a change:

```bash
python - <<'PY'
import json
from pathlib import Path
config = json.loads(Path('configs/paper_argon.json').read_text())
config['model'] = 'gemini-4-carbon'  # Or an independently verified available model.
Path('configs/paper_carbon.json').write_text(json.dumps(config, indent=2) + '\n')
PY
python -m nethack_llm.campaign --config configs/paper_carbon.json \
  --output "$HOME/nethack-runs/carbon-experience-lineage1"
```

Known model IDs from our API setup include `gemini-4-argon`, `gemini-4-carbon`,
`gemini-3.8-flash`, `gemini-4-neon` and `gemini-4-hydrogen`. Availability, quota
and thinking/tool compatibility must be checked for the chosen key/model before
production. The live integration smoke in this repo is Argon, not evidence that
every listed model has passed the full NetHack pipeline.

## 9. Model tools and isolation

Gemini sees `Bash`, `Read`, `Write`, `Edit`, `Glob`, `Grep` and `Skill` tools.
All tool execution takes place inside a persistent per-episode/per-reflection
container; no model-issued shell/Python command executes on the host.

The tool image has Python and pytest but **does not contain NLE**. It has no
provider key, Docker socket, host home, sibling runs or network interface.
The separate NLE container sees the environment and writes host-only evidence.
The actor receives only a per-game Unix socket for the authenticated public
`nh.sh` interface. One single server thread owns all NLE operations.

Protected host-supplied actor files (`nh.sh`, guide, interface, capabilities,
workspace API) are mounted read-only. The episode's learned-library projection
and temporary notes are local copies, and are discarded for persistence
purposes after the game. A reflector sees a writable inventory but read-only
feedback containing only its own lineage's selected games and accepted history.
It receives no live game socket and cannot access the next seed's state.

For rootless/shared Docker mount setup, the workspace directory permits host
traversal/listing; writes remain owner-only. Provider credentials and host-only
raw evidence are not stored there. Protect the enclosing run root according to
your machine's user-access policy.

Native skill projection uses the retained `AGENTS.md`/`.agents/skills` layout.
The string `codex` in the schema/projection helper selects this filesystem
layout; the provider and run backend remain explicitly Gemini. No Codex model
is called by the portable Gemini path.

## 10. Reflection and validation

Actor instructions and the substantive reflection prompt come from the retained
v4 modules. `output/.../reflection/prompt.txt` saves the exact prompt provided.
Reflection receives the ten raw game directories, scores and history, every
accepted earlier inventory, advisory score-best metadata, and protocol guides.

The validator enforces the original file/layout, skill, Python capability,
failure/artifact ownership and reciprocal-link constraints. Failures must cite
available own-lineage trajectory IDs. Reflection must also write the original
proposal/evidence/changes/critique/final-decision/validation-notes review.

Candidate tests and callable entrypoints execute only in a disposable,
networkless Docker copy. The host performs static/metadata validation and never
executes generated strategy code directly. Candidate snapshots and every
validation failure remain saved. Repairs continue the same Gemini conversation.
Only a valid candidate is published; exhausted invalid candidates cause a
recorded unchanged-inventory rollback, not silent deletion of evidence.

Persistent files must be registered. Merely writing a useful `memory/main.md`
without its artifact/failure links is not enough. Use the exact schema guide in
the supplied reflection workspace rather than inventing a similar JSON format.

## 11. Saved data

```text
RUN/config.json
RUN/provenance.json                  Source, guide and image bindings
RUN/status.json
RUN/checkpoints/checkpoint_NNN/inventory/
RUN/epochs/epoch_NNN/summary.json     Scores, median/max, dungeon depth
RUN/epochs/epoch_NNN/games/GAME_ID/
  launch.json
  workspace/                         Episode-local projected library and scratch
  actor/events.jsonl                 Exact model inputs/outputs and tool results
  actor/conversation.json
  actor/agent_result.json
  wire/REQUEST_ID/request.json        No authentication headers
  wire/REQUEST_ID/response.json       Complete provider output/usage
  wire/REQUEST_ID/dispatch.json
  wire/REQUEST_ID/status.json
  wire/REQUEST_ID/unknown.json        When the generation outcome is unknown
  wire/usage.json
  evidence/game_trace.jsonl          Every durable primitive transition
  evidence/nh_http_trace.jsonl       Public-interface requests/responses
  evidence/state.json
  evidence/environment_result.json
  result.json                       Identity, metrics and artifact hashes
RUN/epochs/epoch_NNN/reflection/
  prompt.txt
  workspace/feedback/
  wire/
  attempt_NNN/
  candidate_NNN/
  validation_NN.json
  validation_copy_NN/
  publication.json
```

Keep all files, including unsuccessful attempts. The game socket is ephemeral
infrastructure, and `capability.txt` is a local per-game capability rather than
an API credential. Do not publish raw run roots casually: they contain full
reasoning/tool trajectories and generated code even though provider headers
are excluded. Git ignores run roots by default.

## 12. Tokens and cost

Provider usage is recorded for every successful generation. Generated output
is `candidatesTokenCount + thoughtsTokenCount`; the reported thinking count is
a subset of that output and must not be added a second time. Prompt tokens
already include cached input; split cached and uncached rates for estimates.

Unknown transport outcomes receive a separate output reservation; they are not
fabricated successful generations or verified billing. Failed HTTP responses
and all retried requests remain separately saved. Do not mix a paper learning
cost axis with all billed compute: learning through checkpoint c uses prior
game batches and reflection through c, while all-compute also includes the
current checkpoint's scored games.

Use [Google's current pricing](https://aistudio.google.com/docs/pricing) and
state the valuation date. Carbon/Argon promotional prices change on December 1,
2026. Preserve raw usage so prices can be recomputed later. A provider invoice
can differ from a usage-based estimate.

Generate a read-only raw-score/token/cost summary from the retained provider
responses, without making any API calls:

```bash
python scripts/summarize_run.py "$HOME/nethack-runs/argon-experience-lineage1" \
  --output "$HOME/nethack-reports/argon-experience-lineage1"
```

The report emits JSON and a checkpoint CSV. It prices Carbon/Argon generations
by their dispatch date across the December 1 rate change. Update explicitly
verified pricing when using the helper beyond the documented tariff period.
Unknown reservations remain separate from the observed-cost total. A smoke
publication at CP1 does not create an invented CP1 performance point.

## 13. Resume and failures

Run the identical command against the same root to reuse completed, hash-bound
games and accepted publications. The config, package sources and image IDs
must still match the root's provenance. One root is protected by a file lock.

An incomplete game or reflection is **not automatically replayed**. Inspect its
process/container identity, dispatch records, raw trace, model usage and any
unknown generation first. The current portable backend deliberately fails
closed on an unsealed existing attempt. Preserve the directory and document a
same-seed recovery rather than overwriting it or drawing an easier seed.

HTTP 429 and transient 5xx/transport failures receive bounded backoff/retries
within the same model decision. Do not restart a whole game because a request
was slow. Exhausted/ambiguous failures require inspection. Tool timeouts stop
the tool sandbox before any later tool can run, preventing a timed-out command
from continuing alongside its successor.

Do not edit source files, retag images or change limits mid-run. For an
intentional new treatment, create a new config/root and record its provenance.
Do not call a partial checkpoint complete because nine of ten games finished.

## 14. Before claiming a production lineage is complete

- CP0–40 each have ten verified game results: 410 games, no missing slots.
- Forty reflection publications bind their accepted or rolled-back inventories.
- Every next actor uses the preceding published inventory; CP0 has no learned
  inheritance from another run.
- Seed schedule, role, 50k actions and two-hour limits match the frozen config.
- Exact actor/reflector input-output traces and provider usage are retained.
- Unknown charges and failed requests remain explicitly separate.
- Raw mean, median, max score, depth and action metrics are recoverable.
- Smoke results never enter production aggregates.
- Review sampled actual actor and reflector conversations periodically; green
  mechanical checks alone do not establish sensible behavior or artifact reuse.
