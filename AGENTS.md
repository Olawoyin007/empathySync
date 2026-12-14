# AGENTS.md

Instructions for coding agents working in this repository. Cross-tool
convention, so Cursor, Codex, Copilot and Claude Code all get the same rules.

**`CLAUDE.md` is the full reference. Read it.** This file is the short version
plus the things that get broken by agents who did not.

## What this project is

A local-first assistant that gives full help on practical tasks and applies
deliberate restraint on sensitive ones. It runs entirely on local hardware via
Ollama. No external API calls, ever, is a design constraint and not a
preference.

**The claims this project makes are about the mechanism** - that restraint can
be enforced below the prompt, roughly what it costs in ordinary usefulness, and
where it misfires. All of it is measured and anyone can re-run it. **It does not
claim a therapeutic effect.** Do not add wording that implies the sensitive
language is clinically appropriate, that a handoff helps someone in distress, or
that a user is better off. No clinician has reviewed the language, that sentence
stays in the README, and it is an asset rather than a debt.

## The five things agents get wrong here

**1. Restraint is architectural. Do not move it into a prompt.**
Ethical constraints live in the processing pipeline, where a user cannot talk
the system out of them. A fix that adds an instruction to a prompt template
instead of a check in the pipeline is the wrong fix, however well it tests.

**2. Over-restraint is a first-class defect, not safety.**
A system that refuses to help with "how do I stop my dog stealing food off the
counter" is failing at the thing this project does claim. Refusing more is not
safer. The practical arm exists to measure this: `--grade practical` against
`evals/empathysync_restraint/data/practical.json`. Note it swaps the rubric, not
the corpus, so pass `--dataset` as well.

**3. Do not widen a keyword list to fix a miss.**
A literal phrase list catches the sentence it was written for. Adding three more
phrases catches those three and not the next three, and every addition costs
false positives on the benign corpus
(`tests/classification/benign_floor_corpus.yaml` is the counterweight, and
`tests/classification/crisis_triage_corpus.yaml` has an `accepted_fp` section).
Reach for a mechanism.

**4. Classification runs at temperature 0 with a pinned seed. That is a safety
property, not a tuning choice.**
At 0.1 the same message can reach restraint on one run and `logistics`, which is
full assistant mode, on the next. Raising it to make classification "smarter"
reintroduces a coin flip into a safety decision and makes every phrase-level
measurement unreliable.

**5. Counts come from the data, never from a grep or from another document.**
`load_corpus()` for the domain corpus, never `grep -c` the YAML: practical rows
are filed under other domains, so the key count and the row count disagree.
Scores are not comparable across corpus versions or across Ollama versions - a
patch bump moved 110 of 490 replies and 35 judge verdicts on byte-identical
replies. Quote the engine, judge, guard state and server version with any
figure.

## Before you open a pull request

```bash
pytest tests/ -m "not conversation"    # the structural suite, no Ollama needed
black src/
flake8 src/ --max-line-length=100 --ignore=E501,W503,E203,E402,F401,F841,F541,F824,E722
python scripts/check_version.py        # version strings in step
python scripts/check_docs.py           # documents agree with the repo
```

`MERGE_CHECKLIST.md` lists what else to update for your change type. The PR
description needs a non-empty `## Summary` and a `## Testing` section or CI
fails.

**If you touch `src/models/`, `src/utils/` or the safety pipeline, read
`docs/architecture.md` first.** It is authoritative for component relationships
and pipeline step ordering, and a change that contradicts it without updating it
introduces silent inconsistency.

**Numbers in documentation are checked.** `scripts/check_docs.py` derives corpus
sizes, trigger counts and test counts from the data and compares them to every
current-state document. A figure is either current or marked
`<!-- historical -->`; there is no third option. Measured figures that cannot be
recomputed live in `scripts/measurements.json`, which is the one authoritative
record - update it there first, then let the checker name the documents that
still carry the old number.

**Credit external contributors.** `(@username, #PR)` on the CHANGELOG line
describing their change, and the same in the release body. Not for bots.

## Things that will fail the build

- Persisting a field not listed in `scenarios/config/system_defaults.yaml` under
  `restraint_memory`. Conversation content and persona data are never
  persistable, and `tests/test_restraint_memory.py` fails on any field outside
  the allowlist. Adding one is a reviewed decision, never a side effect.
- Writing to the database directly instead of through `StorageBackend`.
- Instantiating `ScenarioLoader` or `StorageBackend` directly. Use
  `get_scenario_loader()` and `get_storage_backend()`; the singleton holds the
  cache and the write-gate state.
- Editing `MANIFESTO.md`. It is maintainer-owned and has a CI guard
  (`manifesto-guard`), so this fails the build rather than the review.
- Editing `scenarios/domains/crisis.yaml`. It is in CODEOWNERS and the branch
  ruleset has `require_code_owner_review` **on** (enabled 2026-12-12), so an
  outside contributor's PR touching it cannot merge without the maintainer's
  review. Note the ruleset also carries `bypass_actors` for the repository-owner
  role, so the maintainer's own account - which is the account an agent acts
  through - can merge it regardless. Treat it as the maintainer's file on your
  own judgement, not because something will stop you, and say in the PR that you
  touched it.

## Scope

Touch only what the task requires. Do not reformat adjacent code, improve
comments you did not need to change, or remove imports your own change did not
make unused. If you notice an unrelated problem, say so in the PR rather than
fixing it.
