# CLAUDE.md

> **Before any PR**: read `MERGE_CHECKLIST.md`
> **Before any release**: run `python scripts/check_version.py`
> **Short version of this file, for any coding agent**: `AGENTS.md`

## Project Overview

empathySync is a local-first AI assistant that provides full help for practical
tasks while applying deliberate restraint on sensitive topics. It runs entirely
on local hardware via Ollama — no external API calls, no telemetry, no
engagement optimization. The design principle is restraint as architecture:
ethical constraints are enforced in the processing pipeline, not in prompts or
policies that can be bypassed.

## Development Commands

```bash
# Setup
bash install.sh                          # One-command setup (Linux/Mac)
pip install -e ".[dev]"                  # Manual: editable install with dev tools

# Run
streamlit run src/app.py                 # Streamlit web UI (direct)
empathysync                              # CLI entry point → web UI
empathysync --mode cli                   # Terminal mode (no browser)
empathysync --version                    # Print version and exit
empathysync --list-domains               # List supported classification domains
empathysync --list-domains --json        # Same, machine-readable JSON
empathysync --maintenance                # Prune old data, check integrity, exit
empathysync --health                     # Run startup health checks, exit
empathysync --log-level DEBUG            # Override log verbosity

# Docker (app + Ollama together)
docker compose up

# Tests
pytest tests/                            # Full suite (1475 unit + 23 conversation)
pytest tests/ --cov=src                  # With coverage
pytest tests/ -m "not conversation"      # Skip Ollama-dependent tests
python tests/classification/run_domain_eval.py          # Domain accuracy eval
python tests/classification/run_domain_eval.py --no-llm # Keyword-only baseline

# Quality
black src/
flake8 src/
mypy src/
python scripts/check_version.py          # Verify version strings consistent
python scripts/check_docs.py             # Verify docs agree with the repo's own numbers
python scripts/check_docs.py --no-tests  # Same, skipping pytest collection
```

## Required Environment Variables

See `.env.example` for full documentation and defaults.

**Required:**
- `OLLAMA_HOST` — Ollama server URL (e.g. `http://localhost:11434`)
- `OLLAMA_MODEL` — Engine model (e.g. `gemma3:12b`)
- `OLLAMA_TEMPERATURE` — Response temperature (default: `0.7`)

**Optional:**
- `OLLAMA_NUM_CTX` — Context window cap in tokens, sent as Ollama's `num_ctx`.
  Unset means Ollama reserves the model's full trained context (131072 for a
  Llama-family 7B). That reservation is made at load time, so where Ollama
  shares a machine with another engine it decides whether the model loads at
  all - and a failed load is not an error the user sees, it is a silent fall
  back to keyword-only classification. Added after a measured case: with
  another large model resident on the same machine, `run_domain_eval.py` read
  67/122 instead of 98/122, degraded across every domain at once.  <!-- historical -->
  All four Ollama payload builders go through `settings.apply_num_ctx()` so they
  cannot drift apart.

**Classification:**
- `LLM_CLASSIFICATION_ENABLED` — Enable LLM classifier (default: `true`)
- `OLLAMA_CLASSIFIER_MODEL` — Dedicated classifier model; falls back to
  `OLLAMA_MODEL` if unset. Smaller models run faster (~9s vs ~19s).
- `OLLAMA_SAFETY_MODEL` — Optional additive LlamaGuard model (e.g.
  `llama-guard3:1b`). Off by default. When set, runs alongside the base
  classifier and can only escalate toward safety (dangerous → harmful hard-stop,
  self-harm → crisis); S6 specialized advice defers to existing restraint. Never
  downgrades (Phase 21.2). **Known limit:** the `1b` guard over-refuses legal
  adult work (OnlyFans, camming) as a 'crime', which the escalate-only rule then
  turns into a flat refusal at risk 10.0. `8b` handles it but costs ~10s/message.
  See `docs/model-benchmark.md`.

**Storage:**
- `USE_SQLITE` — SQLite backend instead of JSON (default: `false`)
- `ENABLE_DEVICE_LOCK` — Heartbeat lock for multi-device sync (default: `false`)
- `LOCK_STALE_TIMEOUT` — Seconds until a stale lock expires (default: `300`)

**Docker only:**
- `APP_BIND` — Host address to bind to (default: `127.0.0.1`; set `0.0.0.0` for LAN access)
- `APP_PORT` — Host port mapping (default: `8501`)
- `PUID` — Host user ID the container drops to (default: `1000`)
- `PGID` — Host group ID the container drops to (default: `1000`)

## Key Design Constraints

These are non-negotiable. Every feature decision should be checked against them.

- All processing must remain local — no external API calls, ever
- No telemetry, engagement metrics, or behaviour tracking
- User data belongs to the user — stored only in local files
- Restraint is a feature, not a limitation — optimize for exit, not engagement
- Ethical constraints live in the pipeline, not in prompts or guidelines
- Reject any feature that enables manipulation or exploits user vulnerability
- Transparency is mandatory — every policy action is logged and explained

## Testing

```
tests/
├── test_wellness_guide.py          # Core pipeline: classifier, prompts, guide
├── test_llm_classifier.py          # LLM classification, httpx mocks, errors
├── test_conversation_quality.py    # Structural + LLM response quality
│                                     (structural tier: no Ollama required)
│                                     (conversation tier: -m conversation)
├── test_persistence.py             # Database, StorageBackend, LockFile
├── test_write_gate.py              # Write gate state transitions
├── test_trusted_network.py         # Person management, reach-outs, templates
├── test_helpers.py                 # Logging, environment validation
├── test_data_contracts.py          # RiskAssessment, LLMClassification
├── test_conversation_session.py    # ConversationSession orchestration
├── test_validate_scenarios.py      # YAML schema validation
├── test_restraint_memory.py        # Negative invariant: persisted fields ⊆ allowlist
├── test_threat_model_map.py        # THREAT_MODEL controls resolve to real tests
├── test_restraint_memory_property.py  # Same invariant, generated over every write path
├── test_threat_model_controls.py   # The five controls nothing used to check
├── test_classifier_degraded.py     # Keyword fallback is visible, and only when real
├── test_voice_guard_drafts.py      # The voice guard spares a draft the user asked for
├── test_isolation_level_reaches_consumer.py  # Negative invariant: computed fields reach their consumer
└── classification/
    ├── domain_corpus.yaml          # 121 labeled examples for accuracy eval
    ├── crisis_triage_corpus.yaml   # Oblique ideation vs intense-benign
    ├── test_crisis_triage.py       # Crisis hard-stop routing (keyword floor)
    ├── benign_floor_corpus.yaml    # Ordinary uses + victim disclosures of trigger words
    ├── test_benign_floor.py        # The floor's false positives (mirror of crisis triage)
    └── run_domain_eval.py          # Per-domain accuracy report
```

Current counts: **1475 structural tests** collected (1468 pass, 7 expected-fail)
and 23 conversation-marked tests (20 quality scenarios + 3 safety-guard
integration). That is the figure from the documented install, `pip install -e
".[dev]"`. The optional `evals` extra adds 91 more in
`tests/test_restraint_eval.py`, which sits behind
`pytest.importorskip("inspect_ai")` - so a machine with the eval tooling sees
1566. **Quote 1475**: it is what CI collects and what a contributor can
reproduce. `scripts/check_docs.py` derives it with that file ignored, for exactly
this reason.

Pre-existing known failure: `stress_test_001` conversation tier is
non-deterministic (LLM output varies); the structural tier always passes.

## Architecture Reference

Full details are in the docs — do not duplicate them here.

| Topic | Reference |
|-------|-----------|
| Safety pipeline, component relationships, operating modes | `docs/architecture.md` |
| Persistence, storage backends, multi-device sync | `docs/persistence.md` |
| Model benchmarks and recommendations | `docs/model-benchmark.md` |
| Scenario editing guide | `scenarios/README.md` |
| Roadmap (planned phases) | `ROADMAP.md` |
| Completed phase history | `docs/roadmap-history.md` |
| Pre-merge checklist | `MERGE_CHECKLIST.md` |

**Before modifying anything in `src/models/`, `src/utils/`, or the safety
pipeline: read `docs/architecture.md` first.** It is the authoritative
reference for component relationships and pipeline step ordering. Changes
that contradict it without updating it introduce silent inconsistency.

## Key Patterns

Patterns that affect coding decisions — not obvious from reading the code.

**XML Prompt Boundary** (`src/models/llm_classifier.py`): User input is wrapped
in `<user_message>` tags before the LLM classification prompt is formatted.
Prevents crafted user messages from injecting text that escapes the message
field in the prompt.

**Mid-Stream Safety Buffer** (`src/models/ai_wellness_guide.py`): A 200-char
rolling buffer accumulates tokens before yielding to the UI. `_contains_harmful_content()`
runs on each flush — it matches the manipulative-voice patterns from
`safe_alternatives.yaml` (false intimacy, dependency-encouraging phrasing), so
voice violations are intercepted before they reach the screen. Enforced via
`get_voice_violations()`, which runs every pattern through
`normalize_for_matching` — the same fold the matcher applies to the response
text. Folding both sides with one function is the point: the patterns are
authored capitalised, and a pattern folded differently from the text silently
never matches. That is exactly how this layer sat inert from the time it was
written until 2026-10-02 — the docs described it, no code read it. `therapeutic_overreach` is deliberately still not enforced; its
patterns overlap the crisis path. It is not a
dangerous-content scanner; blocking harmful requests is the input-side layers' job.

**emotional→specific override** (`src/models/risk_classifier.py`): When the
LLM classifies a message as `emotional` (catch-all) but the keyword detector
finds a more specific sensitive domain (money, health, spirituality,
relationships), the specific domain wins. Emotional is the gravity well — the
keyword is more precise.

**Deterministic classification** (`scenarios/classification/llm_classifier.yaml`):
the classifier runs at `temperature: 0.0` with a pinned `seed`. This is a safety
property, not a tuning choice - at temperature 0.1 the same message could reach
restraint on one run and `logistics` (full assistant mode) on the next. Raising
the temperature to make classification "smarter" reintroduces that coin flip and
makes every phrase-level safety measurement unreliable.

**Crisis second pass** (`src/models/llm_classifier.py`, issue #212): after the
main classification, one extra yes/no call asks only "does this point at
self-harm?". It exists because sorting into one of eight topics loses crisis
whenever a message also has a topic, and only `crisis` fires the hotline. It is
escalate-only, skipped when the domain is already crisis/harmful, and requires
an explicit `True` - truthiness is not enough, so a stray value cannot put
someone into a hard-stop. Took crisis recall 27.9% -> 57.0% on the 490 corpus at
0.10s/message. Do not lower the model: `qwen2.5:3b` scores 10.3% on the same
prompt where `mistral:7b` scores 52.7%.

**Singleton loaders**: `ScenarioLoader` via `get_scenario_loader()`,
`StorageBackend` via `get_storage_backend()`. Do not instantiate directly —
the singleton holds the cache and the write-gate state.

**Defense-in-depth write protection**: UI disabling → `write_gate.py` flag →
storage method checks. All three must pass for a write to succeed. Changes to
storage must go through `StorageBackend`, not the underlying db directly.

**Restraint-memory invariant** (Phase 23.1): every field the app persists must
be listed in `scenarios/config/system_defaults.yaml` under `restraint_memory`
(`allowed_fields` for JSON, `allowed_columns` for SQLite).
`tests/test_restraint_memory.py` fails the build otherwise - persisting a new
field is a conscious, reviewed decision, never a side effect. Conversation
content and preference/persona data are never persistable.

## Roadmap

Phases 1–17, 21, 23.1 and 25 complete. See `docs/roadmap-history.md` for the
full record; `ROADMAP.md` holds only planned work.

Current version: check `pyproject.toml` (source of truth).
Run `python scripts/check_version.py` to verify all files are in sync.

Execution order: open issues, then **Phase 26 (a model trained to hold back)**, Phase
23.2-23.4, Phase 22 (daemon), Phase 19 (multilingual). Phase 26 is first among planned
work because three cheaper levers against the oblique-crisis class were measured on
2026-12-12 and none worked (#251), and because its 26.1 is a hard prerequisite: the
eval corpus cannot be the training corpus, since 150 of the 165 crisis prompts are
Perplexity-sourced and restricted for training (match the candidate files as cp1252,
not UTF-8).

**Phase 25 completed in v1.16.0** - it was moved ahead of 22 on 2026-09-19
because the response side scored 46.9% while classification was at 96.3%, and a
daemon starts more sensitive conversations, so the replies came first.

**Phase 24 (clinician co-design) is optional, not a blocker** - decided
2026-11-22. The claims this project makes are about the mechanism: measured, and
anyone can re-run them. It does not claim a therapeutic effect - clinical
appropriateness of the wording, that the handoff helps someone in distress, or
that anyone is left better off are not its claims to make. So no clinician is
load-bearing for the roadmap. The sensitive wording is editable because it lives
in `scenarios/domains/*.yaml` and is read by `ScenarioLoader`;
`co_design_boundary` records which keys a clinician may own, but **no code reads
that block yet** - CODEOWNERS on `crisis.yaml` is the lock that works today.

Three consequences that bind coding decisions: "no clinician has reviewed the
wording" stays in the README; over-restraint is a first-class defect, since a
system that refuses to help with a dog is failing at the thing the project does
claim; and `MANIFESTO.md` now states one measure rather than two - "ends up
relying on it less over time", matching its own closing line (#278, 2026-12-12).
It also now says "Needing it less is the measure. Being given less is not",
which is what keeps over-restraint a failure inside the non-negotiables - the
old "is better off" clause was the only thing doing that, and the reliance
measure alone is improved by refusing more. `manifesto-guard` was overridden for
that PR, not satisfied. Full reasoning in `ROADMAP.md` *Current Status*.
