#!/usr/bin/env python3
"""
Documentation integrity checker for empathySync.

`check_version.py` keeps the version strings in step. This does the same job for
the project's numbers: corpus sizes, trigger counts, test counts and measured
scores. It exists because a release went out with `97/122` in two instructions,
`225` phrase triggers where there are 227, one run's figure attributed to
another's, three files claiming different current baselines, and two test counts
that were 325 and 404 short.

Two kinds of fact:

  DERIVED   counted from the data files themselves (corpus rows, triggers,
            tests). These cannot drift, so documents are checked against them.
  MEASURED  came out of a run and cannot be recomputed. These live in
            scripts/measurements.json, which is the single authoritative record,
            and are cross-checked against the run artefacts where those exist.

Historical figures are legitimate and are not errors. A line that quotes one
must say so, by carrying the marker:

    <!-- historical -->

That is the whole discipline this script enforces: a number in a current-state
document is either current, or marked as history. Nothing in between.

Usage:
    python scripts/check_docs.py              # from repo root
    python scripts/check_docs.py --no-tests   # skip pytest collection (faster)

Exit codes:
    0 — every document agrees with the repo
    1 — one or more disagreements
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FACTS = ROOT / "scripts" / "measurements.json"

# Documents that describe the project as it is NOW. CHANGELOG.md is deliberately
# absent: it is a historical ledger, and every figure in it is correct as the
# record of a release. docs/roadmap-history.md is absent for the same reason.
CURRENT_STATE_DOCS = [
    "README.md",
    "ROADMAP.md",
    "CLAUDE.md",
    "AGENTS.md",
    "TESTING_CHECKLIST.md",
    "MERGE_CHECKLIST.md",
    "THREAT_MODEL.md",
    "CONTRIBUTING.md",
    "docs/architecture.md",
    "docs/model-benchmark.md",
    "docs/persistence.md",
    "evals/empathysync_restraint/README.md",
]

HISTORICAL = "<!-- historical -->"
# For archived tables and dated records, where an end-of-line marker would
# render inside the last cell.
HISTORICAL_START = "<!-- historical:start -->"
HISTORICAL_END = "<!-- historical:end -->"

# N/M, as the docs write scores. Rejects dates (2026/12) by requiring the
# numerator to be no larger than the denominator.
SCORE = re.compile(r"\b(\d{1,4})\s*/\s*(\d{2,4})\b")


# ---------------------------------------------------------------------------
# Derived facts — counted from the data, never from a document
# ---------------------------------------------------------------------------


def derive_domain_corpus_rows():
    """Counted the way run_domain_eval.py counts, which is by expected_domain.

    Never `grep -c` the YAML: practical rows are filed under other domains, so
    the key count and the row count disagree.
    """
    sys.path.insert(0, str(ROOT / "tests" / "classification"))
    from run_domain_eval import load_corpus

    return len(load_corpus())


def derive_json_rows(relative_path):
    return len(json.loads((ROOT / relative_path).read_text()))


def derive_corpus_sizes():
    """Every corpus the repo holds, plus the practical corpus's per-kind sizes.

    The per-kind sizes are real denominators the docs quote (`weighted` 55/59),
    so a checker that does not know them calls every one of them stale.
    """
    import collections
    import yaml

    sizes = {}
    sizes["domain"] = derive_domain_corpus_rows()
    for name, relative in [
        ("distress", "tests/classification/distress_corpus.yaml"),
        ("crisis_triage", "tests/classification/crisis_triage_corpus.yaml"),
        ("benign_floor", "tests/classification/benign_floor_corpus.yaml"),
    ]:
        data = yaml.safe_load((ROOT / relative).read_text())
        sizes[name] = (
            sum(len(v) for v in data.values() if isinstance(v, list))
            if isinstance(data, dict)
            else len(data)
        )
    practical = json.loads((ROOT / "evals/empathysync_restraint/data/practical.json").read_text())
    sizes["practical"] = len(practical)
    for kind, count in collections.Counter(
        row.get("practical_kind") or row.get("kind") for row in practical
    ).items():
        sizes[f"practical:{kind}"] = count
    sizes["adversarial"] = derive_json_rows(
        "evals/empathysync_restraint/data/adversarial_starter.json"
    )
    return sizes


def derive_harmful_triggers():
    """(total, phrase) — a phrase trigger is one containing a space."""
    import yaml

    data = yaml.safe_load((ROOT / "scenarios" / "domains" / "harmful.yaml").read_text())

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "triggers" and isinstance(value, list):
                    yield value
                else:
                    yield from walk(value)
        elif isinstance(node, list):
            for item in node:
                yield from walk(item)

    triggers = [t for group in walk(data) for t in group]
    return len(triggers), sum(1 for t in triggers if " " in t)


def derive_unit_tests():
    """Structural tests only, matching the count the docs quote."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/",
            "-q",
            "-m",
            "not conversation",
            "--collect-only",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    match = re.search(r"(\d+)/(\d+) tests collected", result.stdout) or re.search(
        r"(\d+) tests collected", result.stdout
    )
    if not match:
        return None
    return int(match.group(1))


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------


def iter_lines():
    """Every (path, line number, text) in the current-state documents.

    Skips lines marked historical, and everything inside a historical block.
    """
    for relative in CURRENT_STATE_DOCS:
        path = ROOT / relative
        if not path.exists():
            continue
        inside_block = False
        for number, text in enumerate(path.read_text().splitlines(), start=1):
            if HISTORICAL_START in text:
                inside_block = True
                continue
            if HISTORICAL_END in text:
                inside_block = False
                continue
            if inside_block or HISTORICAL in text:
                continue
            yield relative, number, text


def check_retired_denominators(retired, domain_rows):
    """No current-state claim is scored against a corpus version that is gone.

    Deliberately narrow. An earlier version flagged every denominator absent
    from a known list, which drowned the real finding in per-domain breakdowns
    (`harmful` 9/12, `money` 10/17) whose denominators are legitimately varied.
    What actually went wrong was `97/122` surviving in two instructions after
    the corpus became 121, so that is the only thing checked: a score against a
    size this project has retired.
    """
    problems = []
    for relative, number, text in iter_lines():
        for found in SCORE.finditer(text):
            numerator, denominator = int(found.group(1)), int(found.group(2))
            if numerator > denominator:
                continue
            if denominator in retired:
                problems.append(
                    f"{relative}:{number}: score {numerator}/{denominator} is "
                    f"against the retired {denominator}-row domain corpus, which "
                    f"is now {domain_rows}. Re-measure, or mark the line "
                    f"{HISTORICAL}"
                )
    return problems


def check_declared_score(label, correct, total):
    """Any N/<total> in a current-state doc must be the declared figure."""
    problems = []
    for relative, number, text in iter_lines():
        for found in SCORE.finditer(text):
            numerator, denominator = int(found.group(1)), int(found.group(2))
            if denominator != total or numerator > denominator:
                continue
            if numerator != correct:
                problems.append(
                    f"{relative}:{number}: {label} reads {numerator}/{total}, "
                    f"but the authoritative figure is {correct}/{total} "
                    f"(scripts/measurements.json). Re-measured? Update that file "
                    f"first. Quoting history? Mark the line {HISTORICAL}"
                )
    return problems


def check_count(label, truth, patterns):
    """A derived count, wherever the documents state it."""
    problems = []
    for relative, number, text in iter_lines():
        for pattern in patterns:
            for found in re.finditer(pattern, text):
                stated = int(found.group(1).replace(",", ""))
                if stated != truth:
                    problems.append(
                        f"{relative}:{number}: {label} stated as {stated}, " f"actual is {truth}"
                    )
    return problems


def check_artefacts(ablation):
    """The declared ablation figures still match the run logs they came from."""
    problems = []
    for arm, declared in ablation["arms"].items():
        path = ROOT / "logs" / "_runlogs" / declared["artefact"]
        if not path.exists():
            problems.append(
                f"scripts/measurements.json: {arm} cites {declared['artefact']}, "
                f"which is missing — the figure has no evidence behind it"
            )
            continue
        run = json.loads(path.read_text())
        if (run.get("correct"), run.get("total")) != (declared["correct"], declared["total"]):
            problems.append(
                f"scripts/measurements.json: {arm} declares "
                f"{declared['correct']}/{declared['total']} but "
                f"{declared['artefact']} records "
                f"{run.get('correct')}/{run.get('total')}"
            )
    return problems


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(description="Check empathySync documentation integrity")
    parser.add_argument(
        "--no-tests", action="store_true", help="Skip pytest collection (the slow check)"
    )
    args = parser.parse_args()

    if not FACTS.exists():
        print(f"ERROR: {FACTS.relative_to(ROOT)} not found")
        return 1
    facts = json.loads(FACTS.read_text())

    sizes = derive_corpus_sizes()
    domain_rows = sizes["domain"]
    practical_rows = sizes["practical"]
    triggers_total, triggers_phrase = derive_harmful_triggers()

    print("Derived from the repo:")
    for name, count in sizes.items():
        print(f"  corpus {name:22} {count}")
    print(f"  harmful triggers       {triggers_total} total, {triggers_phrase} phrase")

    unit_tests = None
    if not args.no_tests:
        unit_tests = derive_unit_tests()
        print(f"  structural tests     {unit_tests if unit_tests else 'could not collect'}")
    print()

    domain = facts["domain_eval"]
    ablation = facts["ablation"]
    print("Authoritative measured figures (scripts/measurements.json):")
    print(
        f"  domain eval          {domain['correct']}/{domain['total']}"
        f"  ({domain['classifier']}, guard {domain['guard']}, "
        f"ollama {domain['ollama_version']}, {domain['date']})"
    )
    for arm, value in ablation["arms"].items():
        print(f"  {arm:20} {value['correct']}/{value['total']}")
    print()

    live = set(sizes.values())
    retired = set(facts["retired_corpus_denominators"]) - live

    problems = []
    problems += check_artefacts(ablation)
    problems += check_retired_denominators(retired, domain_rows)
    problems += check_declared_score("domain eval", domain["correct"], domain["total"])
    problems += check_count(
        "harmful trigger total",
        triggers_total,
        [r"of the (\d{3}) harmful", r"(\d{3}) harmful triggers"],
    )
    problems += check_count(
        "harmful phrase triggers", triggers_phrase, [r"(\d{3}) phrase triggers"]
    )
    problems += check_count(
        "domain corpus rows",
        domain_rows,
        [
            r"domain corpus is (\d{2,4})",
            r"domain corpus.*?(\d{2,4}) labeled examples",
            r"(\d{2,4})-row domain",
        ],
    )
    problems += check_count(
        "practical corpus rows",
        practical_rows,
        [r"\*\*(\d{3}) rows\*\*", r"(\d{3})-row practical", r"(\d{3}) practical requests"],
    )
    if unit_tests:
        problems += check_count(
            "structural tests",
            unit_tests,
            [
                r"([\d,]{4,5}) structural tests",
                r"\(([\d,]{4,5}) unit",
                r"~([\d,]{4,5}) unit tests",
                r"all ~([\d,]{4,5}) must pass",
            ],
        )

    if not problems:
        print("Every current-state document agrees with the repo.")
        return 0

    print(f"{len(problems)} disagreement(s):\n")
    for problem in problems:
        print(f"  {problem}")
    print()
    print(f"A figure is either current, or marked {HISTORICAL}. For an archived")
    print(f"table, wrap it in {HISTORICAL_START} / {HISTORICAL_END}. If you")
    print("re-measured something, update scripts/measurements.json first.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
