"""Select local game journals and export a standalone, offline comparison."""

from datetime import datetime
from importlib.resources import files
import json

from ..bridge.installer import OPENING_SCENES
from .economy import analyze_run


def first_request(actions):
    with actions.open(encoding="utf-8") as stream:
        for line in stream:
            if '"model_usage"' not in line:
                continue
            row = json.loads(line)
            if row.get("event") == "model_usage" and row.get("requested_at"):
                return datetime.fromisoformat(row["requested_at"]).timestamp()
    return actions.stat().st_mtime


def latest_runs(root, limit, map_name):
    if limit <= 0:
        raise ValueError("--latest must be positive")
    scene = OPENING_SCENES.get(map_name, map_name)
    matches = []
    for path in root.glob("*/result.json"):
        directory = path.parent
        actions = directory / "actions.jsonl"
        if not actions.is_file() or not (directory / "telemetry.jsonl").is_file():
            continue
        try:
            recorded = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if scene is None or recorded.get("scene") == scene:
            matches.append((first_request(actions), directory))
    if not matches:
        raise ValueError(f"No matching game journals under {root}")
    return [path for _, path in sorted(matches, reverse=True)[:limit]]


def write_report(directories, output):
    summaries, turns = [], []
    for directory in directories:
        try:
            summary, rows = analyze_run(directory)
        except (KeyError, ValueError, TypeError) as error:
            raise ValueError(f"Cannot read {directory.name} journal: {error}") from error
        summaries.append(summary)
        turns.append(rows)
    names = [summary["run"] for summary in summaries]
    if len(names) != len(set(names)):
        raise ValueError("Use distinct run directory names for comparison")

    output.mkdir(parents=True, exist_ok=True)
    template = files(__package__).joinpath("report.html").read_text(encoding="utf-8")
    data = json.dumps(dict(runs=summaries, turns=turns), ensure_ascii=False, separators=(",", ":"))
    # This JSON lives in a script element. A journal value must never close it.
    html = template.replace("__REPORT_DATA__", data.replace("<", r"\u003c"))
    (output / "report.html").write_text(html, encoding="utf-8")
    (output / "summary.json").write_text(json.dumps(summaries, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    with (output / "turns.jsonl").open("w", encoding="utf-8") as stream:
        for name, rows in zip(names, turns):
            for row in rows:
                stream.write(json.dumps(dict(run=name, **row), ensure_ascii=False) + "\n")
    return summaries


def analyze(args):
    if bool(args.directories) == (args.latest is not None):
        raise ValueError("Specify run directories or --latest N")
    if args.directories and args.map:
        raise ValueError("--map filters --latest only")
    directories = args.directories or latest_runs(args.runs_root, args.latest, args.map)
    for summary in write_report(directories, args.output):
        work, food = summary["workforce"], summary["food"]
        usage = summary["model_usage"] or {}
        print(summary["run"], f"settlement_s={summary['settlement_s']}",
              f"idle_person_s={work['person_s']['idle']}",
              f"food=+{food['observed_income']}/-{food['observed_spending']}",
              f"unattributed={food['unattributed_net_change']}",
              f"requests={usage.get('requests')} estimated={usage.get('estimated_costs')}")
    print(args.output / "report.html")
    return 0
