# Argon integration smoke test

Completed on 21 November 2026 with `gemini-4-argon` through the existing Google API key.

| Check | Observed result |
|---|---|
| Pinned NLE | `0.9.0+2984b0a`, `NetHackChallenge-v0` |
| Character | Lawful female dwarf Valkyrie |
| Real gameplay | **127 primitive actions**, zero invalid actions |
| Smoke score / maximum depth | 23 / 1 |
| Actor calls | 16 |
| Reflection calls | 12 |
| Reflection validation | Accepted on candidate 1; no validation errors |
| Published inventory | 7 files: helper tool, tests, safe-exploration skill, instructions and reciprocal registries |
| Next actor | Accepted inventory projected into a fresh actor workspace |
| Wire audit | All 28 model requests/responses matched to exact logged inputs/outputs |
| Source audit | Host package hashes unchanged since dispatch; eight active game-image sources matched |
| Completed-run resume | **Zero new model/API requests** |
| Tests | **138 passed, 10 skipped**, including real Docker isolation checks |
| Observed test cost estimate | **$0.431**, not an invoice |

The actor was deliberately stopped after the smoke limit. It did not play a
full two-hour/50k-action episode. The smoke produced one CP0 score and a CP1
inventory; no CP1 game was played and no improvement or plasticity is claimed.
Production instructions use ten full games at each checkpoint through CP40.

The reflector read this game's saved conversation, observations and action
evidence. Its accepted files are bound in
[`smoke_test_evidence.json`](smoke_test_evidence.json). Full prompts, provider
responses, tool results, NLE transitions, validation copies, publication and
inventories remain locally at:

```text
/home/harman/iclr_self_improvement/nethack/gemini_argon_smoke_20261121/run_005
```

Raw traces and generated smoke inventories are not committed to this source
repository. They must not initialize a production lineage. The JSON evidence
contains source/image/artifact hashes and response identities, not API headers
or key values.

## Development incidents retained

Two initial setup attempts failed before any model request because this shared
Docker daemon needed traversable workspace directories and a directory bind
for the Unix socket. Their logs remain in `run_001` and `run_002` beside the
final run.

An earlier development smoke (`run_003`) played 65 primitive actions and
published an eight-file library. It exposed a host validation importer defect:
loading a module without registering it in `sys.modules` falsely rejected a
valid dataclass with postponed annotations. The importer was corrected and a
regression test added; generated strategy code was not repaired by the host.

A subsequent development smoke (`run_004`) played 61 actions and published a
six-file library. The model's first candidate used an import prohibited by the
original protocol; the normal evidence-fed repair fixed it. These development
roots are preserved. The final `run_005` above uses the frozen release source
and passed on its first candidate.

## What remains outside this test

The 10 skipped checks concern optional original native-CLI/Bubblewrap or
host-NLE facilities. The portable backend's actual Docker isolation and real
NLE/provider path were tested separately. This short test does not validate a
complete 41-checkpoint study, long-window context rollover, every provider
outage/recovery case, or other Gemini models. Context rollover, deadline
handling, opaque signature/function-ID preservation, and dataclass entrypoint
loading have focused regression coverage.
