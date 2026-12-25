from contextlib import redirect_stdout
from dataclasses import asdict, replace
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from aoe2_pilot.adapters.aoe2.xs.analysis.economy import analyze_run
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import BUILD_ACTION, EARLY_ECONOMY_SCENE
from aoe2_pilot.adapters.aoe2.xs.runtime import cli, runner
from xs_fixtures import entity, sample


def journals(path, samples, events, scene=EARLY_ECONOMY_SCENE):
    path.mkdir(exist_ok=True)
    for name, rows in (("telemetry", map(asdict, samples)), ("actions", events)):
        (path / f"{name}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    result = dict(scene=scene, evidence=dict(feudal_order_accepted_game_s=23, settlement_game_s=38))
    (path / "result.json").write_text(json.dumps(result), encoding="utf-8")


def observation(turn, second):
    return dict(event="task_observation", turn=turn, game_s=second)


class PostgameTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_elapsed_person_seconds_unknowns_gaps_and_idle_spells(self):
        a = sample(60, entity(1), entity(2, action=BUILD_ACTION), entity(3, action=1),
                   entity(4, action=1, target=40), entity(40, "wood", wood=100))
        b = sample(62, entity(1), entity(4, action=1, target=40))  # off-camera wood
        c = sample(63, entity(1), entity(5))
        samples = [a, b, c, replace(c, game_s=74), replace(c, game_s=76)]
        journals(self.root, samples, [observation(1, 60), observation(2, 62), observation(3, 74)])
        summary, rows = analyze_run(self.root)
        w = summary["workforce"]
        self.assertEqual(w["observed_s"], 5)
        self.assertEqual(w["person_s"], dict(food=0, wood=3, gold=0, stone=0, building=2, idle=7, other=2))
        self.assertEqual(w["idle_share"], 7/14)
        self.assertEqual(w["longest"]["idle"], dict(start_s=60, end_s=63, seconds=3, turn=1, last_turn=2, worker_id=1))
        self.assertEqual(w["longest"]["wood_without_food"]["seconds"], 3)
        self.assertEqual(w["gaps"], [dict(start_s=63, end_s=74, turn=2)])
        self.assertEqual(w["minutes"][0]["workers"]["other"], 1)
        self.assertEqual(rows[1]["idle_by_worker_s"], {1: 1})
        self.assertEqual(rows[1]["worker_ids"]["wood"], [4])

    def test_deposit_on_boundary_is_counted_once_and_unknown_change_is_visible(self):
        berry = entity(4, "berries", food=10)
        worker = entity(1, action=1, target=4, food=7)
        a = sample(1, worker, berry, food=90)
        b = sample(2, dict(worker, food=0), berry, food=97)
        receipt = dict(sequence=7, code=2, target=61, game_s=3, food_before=97)
        c = replace(b, game_s=3, receipt=receipt, food=47)
        events = [observation(2, 1), observation(3, 2),
                  dict(turn=3, receipt=receipt, command=dict(action="train", sequence=7, target=61, game_s=3))]
        journals(self.root, [a, b, c, replace(c, game_s=4, food=51)], events)
        summary, (first, second) = analyze_run(self.root)
        self.assertEqual(first["income"], {"berries": 7})
        self.assertEqual(second["income"], {})
        self.assertEqual(second["spending"], {"train": 50})
        self.assertEqual(second["unattributed"], 4)
        self.assertEqual(summary["food"]["unattributed_net_change"], 4)
        self.assertEqual(second["action_lines"], [2, 3])
        self.assertEqual(second["telemetry_lines"], [2, 4])

    def test_control_debit_uses_effective_stock_time_and_preserves_unconfirmed(self):
        before = replace(sample(16, food=200), backend="aoe2control", queued_units={"villager": 0})
        receipt = dict(sequence=1, code=2, target=61, game_s=17, food_before=200)
        accepted = replace(before, game_s=18, receipt=receipt)
        paid = replace(before, game_s=19, food=150, queued_units={"villager": 1})
        events = [observation(2, 16), dict(turn=2, receipt=receipt,
                                         command=dict(action="train", sequence=1, target=61, game_s=17)),
                  observation(3, 18)]
        journals(self.root, [before, accepted, paid], events)
        _, (first, second) = analyze_run(self.root)
        self.assertFalse(first["spending"])
        self.assertEqual(second["spending"], {"train": 50})
        journals(self.root, [before, accepted], events)
        summary, (first, _) = analyze_run(self.root)
        self.assertEqual(first["unconfirmed"], {"train": 1})
        self.assertEqual(summary["food"]["observed_spending"], 0)

    def test_offline_cli_selects_by_request_time_and_counts_retries_and_resumes(self):
        samples = [sample(2, entity(1)), sample(3, entity(1))]
        usage = dict(event="model_usage", turn=2, game_s=2, requested_at="2026-12-13T00:00:00+00:00",
                     usage=dict(prompt_tokens=100, prompt_cache_hit_tokens=30, prompt_cache_miss_tokens=70),
                     estimated_cost=dict(amount="0.03", currency="CNY"))
        events = [dict(observation(2, 2), farm_targets=["P8"]), usage,
                  dict(event="model_format_retry", turn=2), dict(usage, usage=None, estimated_cost=None),
                  dict(event="resumed"), observation(3, 3), dict(usage, turn=3, game_s=3),
                  dict(event="action_feedback", turn=3, action="gather", reason_code="</script><b>test")]
        journals(self.root / "a", samples, events)
        journals(self.root / "b", samples, [dict(usage, requested_at="2026-12-11T00:00:00Z")])
        journals(self.root / "c", samples, [dict(usage, requested_at="2026-12-09T00:00:00Z")])
        journals(self.root / "d", samples, events, scene="fast-castle")
        output = self.root / "report"
        with patch.object(runner, "run", side_effect=AssertionError), redirect_stdout(StringIO()):
            code = cli.main(["analyze", "--map", "early-economy", "--latest", "2", "--runs-root", str(self.root),
                             "--output", str(output)])
        self.assertEqual(code, 0)
        doc = (output / "report.html").read_text(encoding="utf-8")
        self.assertNotIn("</script><b>test", doc)
        self.assertNotIn("__REPORT_DATA__", doc)
        summaries = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual([s["run"] for s in summaries], ["a", "b"])
        first = summaries[0]
        self.assertEqual((first["feudal_order_s"], first["settlement_s"], first["medal"]), (23, 38, None))
        self.assertEqual(first["highlights"]["retries"], [2])
        self.assertEqual(first["highlights"]["open_farms"]["turn"], 2)
        usage = first["model_usage"]
        self.assertEqual(usage["requests"], 3)
        self.assertEqual(usage["estimated_costs"], {"CNY": "0.06"})
        self.assertEqual(usage["requests_without_cost_estimate"], 1)
        self.assertEqual(usage["input_cache_hit_rate"], .3)
        rows = [json.loads(line) for line in (output / "turns.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[1]["actions"][0]["line"], 8)

    def test_runner_writes_report_after_result_without_changing_exit_status(self):
        snapshot = sample(1, entity(1), entity(2, "town_center"))

        def play(args, *unused, **kwargs):
            journals(args.output, [snapshot], [observation(1, 1)])
            return dict(trial="task", evidence=dict(verified=True), status="task_victory")

        for fail in (False, True):
            output = self.root / str(fail)
            args = SimpleNamespace(confirm_offline_single_player=True, resume=False, profile=self.root, output=output,
                                   map="early-economy", task_mode=True, feudal=False,
                                   seconds=1, listen_wait=1, civ_id=None)
            stdout = StringIO()
            with (patch.object(runner, "prepared_token", return_value=7), patch.object(runner, "Collector") as factory,
                  patch.object(runner, "play", side_effect=play), redirect_stdout(stdout)):
                factory.return_value.__enter__.return_value.wait.return_value = snapshot
                if fail:
                    with patch("aoe2_pilot.adapters.aoe2.xs.analysis.report.write_report", side_effect=OSError):
                        self.assertEqual(runner.run(args, model_factory=Mock), 0)
                else:
                    self.assertEqual(runner.run(args, model_factory=Mock), 0)
            self.assertTrue((output / "result.json").is_file())
            self.assertEqual((output / "postgame/report.html").exists(), not fail)
            self.assertEqual("postgame_error" in json.loads(stdout.getvalue()), fail)
