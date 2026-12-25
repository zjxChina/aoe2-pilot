"""Offline, fixed-input regression checks. A reference is never updated by a run."""

import gzip
from hashlib import sha256
from importlib.resources import files
import json

from ..trials.records import recorded_snapshot
from .early_economy import replay_case
from .regression_report import write_report


FIXTURES = files(__package__).joinpath("fixtures")
REFERENCE = FIXTURES.joinpath("early-economy-baseline.json")
MISSING = object()


def load_suite():
    manifest = json.loads(FIXTURES.joinpath("early-economy.json").read_bytes())
    raw = gzip.decompress(FIXTURES.joinpath("early-economy.json.gz").read_bytes())
    archives = json.loads(raw)
    # CRLF conversions and gzip headers must not change the input identity.
    identity = sha256(json.dumps(manifest, sort_keys=True).encode())
    identity.update(raw)
    cases = {case["id"]: case for case in manifest["cases"]}
    if not cases or len(cases) != len(manifest["cases"]):
        raise ValueError("Expected non-empty cases with unique IDs")
    for key, archive in archives.items():
        archive["frames"] = [recorded_snapshot(row) for row in archive["frames"]]
        archive["run"] = manifest["runs"][key]
    return {"suite": f"early-economy/v{manifest['version']}", "inputs": identity.hexdigest()}, cases, archives


def compare(before, after, path=""):
    """Descend to the changed field, preserving missing keys, nulls and action indices."""
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            field = f"{path}.{key}" if path else key
            yield from compare(before.get(key, MISSING), after.get(key, MISSING), field)
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for index, (old, new) in enumerate(zip(before, after)):
            yield from compare(old, new, f"{path}[{index}]")
    elif before != after or isinstance(before, bool) != isinstance(after, bool):
        yield dict(field=path, before=before if before is not MISSING else "<missing>",
                   after=after if after is not MISSING else "<missing>")


def case_turns(case):
    return [str(t) for t in range(case["first"], case["last"] + 1)]


def validate_reference(reference, identity, selected):
    if not isinstance(reference, dict) or not isinstance(reference.get("cases"), dict):
        raise ValueError("Invalid baseline, expected a results.json file")
    if any(reference.get(key) != value for key, value in identity.items()):
        raise ValueError("Baseline is for a different suite or different inputs")
    for case in selected:
        rows = reference["cases"].get(case["id"])
        if (not isinstance(rows, dict) or rows.keys() != set(case_turns(case))
                or not all(isinstance(row, dict) and row for row in rows.values())):
            raise ValueError(f"Missing or invalid baseline rounds for {case['id']}")


def evaluate(case, archive, expected):
    rows, issues = {}, []
    turns = case_turns(case)
    try:
        for turn, facts in replay_case(case, archive):
            rows[turn] = facts
            changes = list(compare(expected[turn], facts))
            if changes:
                issues.append(dict(turn=int(turn), changes=changes))
        if list(rows) != turns:
            raise ValueError("Incomplete or unordered round sequence")
    except Exception as error:
        # Keep other independent cases runnable, never substitute an old result for a missing turn.
        failed = turns[min(len(rows), len(turns) - 1)]
        issues.append(dict(turn=int(failed), error=f"{type(error).__name__}: {error}"))
    for issue in issues:
        point = archive["turns"][str(issue["turn"])]
        issue.update(case=case["id"], run=archive["run"], settlement=case["run"],
                     game_s=point["game_s"], action_line=point["action_line"], telemetry_line=point["telemetry_line"])
    return rows, issues


def regress(args):
    identity, cases, archives = load_suite()
    unknown = set(args.cases or ()) - cases.keys()
    if unknown:
        raise ValueError(f"Unknown case: {', '.join(sorted(unknown))}. Available: {', '.join(cases)}")
    selected = [case for key, case in cases.items() if not args.cases or key in args.cases]
    baseline = args.baseline or REFERENCE
    if args.baseline and args.baseline.resolve() in {
            (args.output / name).resolve() for name in ("results.json", "diff.json", "report.html")}:
        raise ValueError("Choose a different --output directory to preserve the baseline")
    reference = json.loads(baseline.read_bytes())
    validate_reference(reference, identity, selected)
    results, issues = {}, []
    for case in selected:
        key = case["id"]
        results[key], problems = evaluate(case, archives[case["run"]], reference["cases"][key])
        issues.extend(problems)
        for problem in problems:
            detail = problem.get("error") or json.dumps(problem["changes"][0], ensure_ascii=False)
            print(f"FAIL {key} {case['run']} R{problem['turn']} ({problem['game_s']}s) "
                  f"actions.jsonl:{problem['action_line']} telemetry.jsonl:{problem['telemetry_line']} {detail[:320]}")
    failed = len({problem["case"] for problem in issues})
    turns = {(case["run"], turn) for case in selected for turn in results[case["id"]]}
    summary = dict(cases=len(selected), passed=len(selected) - failed, failed=failed,
                   rounds=len(turns), baseline=baseline.name, issues=issues)
    write_report(args.output, selected, archives, dict(identity, cases=results), summary)
    print(f"{summary['passed']}/{len(selected)} cases matched, {len(turns)} distinct rounds, "
          f"{len(issues)} rounds with differences or errors. Offline only.")
    print(args.output / "report.html")
    return int(bool(issues))
