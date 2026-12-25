"""Maintainer-only export of the fixed, local XS cases. Never reads images or writes a baseline."""

import argparse
import gzip
import json
from pathlib import Path
import re

from aoe2_pilot.adapters.aoe2.xs.trials.records import last_task_panel, trial_records


FIXTURES = Path(__file__).resolve().parents[1] / "src/aoe2_pilot/adapters/aoe2/xs/analysis/fixtures"
SAMPLE_FIELDS = """
game_s civ wood food population cap camera zoom created entities receipt minerals age feudal_state
view_request view_scope scout_berries farm_available building_wood_costs villager_food_cost
feudal_food_cost feudal_research_seconds economic_techs owned_livestock rally_points resource_positions
queued_units depleted_livestock_ids depleted_resource_ids
""".split()
ORDER_FIELDS = """
action action_id actors target turn sequence game_s code building resource resource_id point
site camera_before site_destination direction start_positions queue queue_after queue_after_targets queue_foundation_id
production_kind rally_target rally_resource reassign player_villagers_created_at_receipt technology
research_cost site_wood_cost site_observed_game_s
""".split()


def fields(row, keys):
    return {key: row[key] for key in keys if key in row}


def game_order(command):
    result = fields(command, ORDER_FIELDS)
    if command.get("resource") == "farm" and command.get("work_reassignment"):
        result["work_reassignment"] = {"previous_jobs": [
            fields(job, ("worker", "phase", "kind", "resource", "source_id", "source_status"))
            for job in command["work_reassignment"]["previous_jobs"]]}
    return result


def export_run(path, turns):
    samples, events, orders = trial_records(path)
    checkpoints = {}
    for i, event in enumerate(events):
        turn = event.get("turn")
        if event.get("event") != "task_observation" or turn not in turns:
            continue
        matches = [j for j, s in enumerate(samples)
                   if s.game_s == event["game_s"] and s.view_scope == "full"
                   and s.food == event["food_status"]["stock"]
                   and s.wood == event["resource_allocation"]["resources"]["wood"]["stock"]]
        if len(matches) != 1 or turn in checkpoints:
            raise ValueError(f"Ambiguous observation in {path.name} turn {turn}")
        end = matches[0]
        panel = last_task_panel(events[:i])
        checkpoints[turn] = dict(
            game_s=samples[end].game_s, action_line=i + 1, telemetry_line=end + 1,
            size=event["auto_scout_result"]["client_size"],
            history=[dict(line=j, **fields(row, ("action_id", "action", "game_s", "reason_code", "receipt_status")))
                     for j, row in enumerate(events, 1)
                     if row.get("turn") == turn and row.get("event") == "action_feedback"],
            panel=dict(game_s=panel.get("game_s"), rows=[
                fields(row, ("objective", "checked", "target", "current", "mark"))
                for row in panel.get("rows", ()) if "objective" in row]))
    if turns != checkpoints.keys():
        raise ValueError(f"{path.name} missing turns {turns - checkpoints.keys()}")
    # Locations discovered long before the economic window are still valid camera anchors.
    end = max(row["telemetry_line"] for row in checkpoints.values())
    frames = [fields(vars(s), SAMPLE_FIELDS) for s in samples[:end]]
    return dict(frames=frames, turns=checkpoints,
                orders=[game_order(c) for c in orders if c["turn"] < max(turns)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs-root", type=Path, default=Path("runs"))
    parser.add_argument("--output", type=Path, required=True, help="New .json.gz file to review")
    args = parser.parse_args()
    manifest = json.loads((FIXTURES / "early-economy.json").read_text(encoding="utf-8"))
    result = {}
    for key, name in manifest["runs"].items():
        path = args.runs_root / name
        outcome = json.loads((path / "result.json").read_text(encoding="utf-8"))
        mm, ss = divmod(outcome["evidence"]["settlement_game_s"], 60)
        if key != f"{mm}:{ss:02d}":
            raise ValueError(f"{name} has a different settlement time")
        turns = {t for case in manifest["cases"] if case["run"] == key
                 for t in range(case["first"], case["last"] + 1)}
        result[key] = export_run(path, turns)
    # Only game labels, numeric IDs and codes. Reject paths, free text and unexpected metadata.
    data = json.dumps(result, separators=(",", ":"), ensure_ascii=False)
    for token in re.findall(r'"([^"]*)"', data):
        if not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,52}", token):
            raise ValueError("Unexpected text in fixture, inspect selected fields")
    with args.output.open("xb") as stream, gzip.GzipFile(filename="", mode="wb", fileobj=stream, mtime=0) as out:
        out.write(data.encode("utf-8"))
    print(f"{args.output}: {sum(len(r['turns']) for r in result.values())} checkpoints")


if __name__ == "__main__":
    main()
