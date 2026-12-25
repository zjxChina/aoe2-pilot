"""Exercise the packaged regression suite without game journals, API calls or a game."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aoe2_pilot.adapters.aoe2.xs.analysis import regression
from aoe2_pilot.adapters.aoe2.xs.runtime.cli import main


class RegressionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name)
        self.reference = json.loads(regression.REFERENCE.read_bytes())

    def run_cli(self, *options):
        self.log = StringIO()
        with (redirect_stdout(self.log), redirect_stderr(self.log),
              patch("socket.create_connection", side_effect=AssertionError("network is forbidden")),
              patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.publish",
                    side_effect=AssertionError("game commands are forbidden")),
              patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.run",
                    side_effect=AssertionError("live runner is forbidden"))):
            return main(["regress", "--output", str(self.output), *options])

    def test_fixed_inputs_match_and_retain_the_distinction_between_projection_and_effect(self):
        self.assertEqual(self.run_cli(), 0, self.log.getvalue())
        summary = json.loads((self.output / "diff.json").read_bytes())
        self.assertEqual((summary["passed"], summary["rounds"], summary["issues"]), (25, 45, []))
        results = json.loads((self.output / "results.json").read_bytes())
        self.assertEqual(results, self.reference)
        cases = results["cases"]
        self.assertIn({"action": "camera", "site": "berries-2690"},
                      cases["food-gap"]["31"]["food_plan"]["recheck"])
        self.assertEqual(cases["wood-budget"]["37"]["food_plan"]["affordable"], 2)
        self.assertEqual(cases["new-farmers"]["62"]["actions"][0]["resource_worker_delta_if_applied"],
                         {"wood": -2, "food": 2})
        self.assertEqual(cases["move-farmers"]["62"]["actions"][0]["resource_worker_delta_if_applied"],
                         {"food": 0})
        failed = cases["farm-rejection"]
        self.assertEqual(failed["62"]["actions"][0]["reason_code"], "farm_worker_count")
        self.assertTrue(failed["63"]["follow_up"]["shown"])
        self.assertEqual(failed["63"]["follow_up"]["checks"][0]["options"]["available_by_job"]["idle"], 1)
        self.assertNotIn("follow_up", failed["64"])
        self.assertEqual(cases["farm-follow-up"]["64"]["change"]["farm_orders"][0]["state"], "new_food_worker")
        self.assertEqual(cases["food-reserve"]["65"]["actions"][0]["reason_code"], "upgrade_food_reserved")
        self.assertEqual(cases["queue-two"]["22"]["pending_births"], 2)
        self.assertEqual(cases["age-debit"]["76"]["unconfirmed"], {"research_feudal": 1})
        self.assertEqual(cases["last-income"]["66"]["spending"], 500)
        html = (self.output / "report.html").read_text(encoding="utf-8")
        self.assertIn("research_not_ready", html)
        self.assertIn("research_accepted", html)
        self.assertNotIn("__CASES__", html)

    def test_custom_baseline_reports_one_changed_field_and_preserves_old_results(self):
        old = self.output / "previous.json"
        self.reference["cases"]["farm-rejection"]["63"]["follow_up"]["shown"] = False
        old.write_text(json.dumps(self.reference), encoding="utf-8")
        previous = old.read_bytes()
        args = ["--case", "farm-rejection", "--case", "new-farmers", "--baseline", str(old)]
        self.assertEqual(self.run_cli(*args), 1)
        self.assertEqual(old.read_bytes(), previous)
        summary = json.loads((self.output / "diff.json").read_bytes())
        self.assertEqual((summary["passed"], summary["failed"]), (1, 1))
        issue, = summary["issues"]
        self.assertEqual((issue["case"], issue["turn"], issue["game_s"]), ("farm-rejection", 63, 512))
        self.assertEqual(issue["changes"], [dict(field="follow_up.shown", before=False, after=True)])
        self.assertIn(f"actions.jsonl:{issue['action_line']}", self.log.getvalue())
        self.assertIn(f"telemetry.jsonl:{issue['telemetry_line']}", self.log.getvalue())
        self.assertIn("follow_up.shown", (self.output / "report.html").read_text(encoding="utf-8"))

    def test_bad_inputs_cannot_become_a_passing_reference(self):
        old = self.output / "results.json"
        old.write_text(json.dumps(self.reference), encoding="utf-8")
        other = self.output / "other.json"
        other.write_text(json.dumps(dict(self.reference, inputs="other")), encoding="utf-8")
        for args in (["--case", "missing"], ["--baseline", str(old)], ["--baseline", str(other)]):
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.run_cli(*args)
            self.assertEqual(error.exception.code, 2)
        self.assertFalse((self.output / "diff.json").exists())
        self.assertEqual(json.loads(old.read_bytes()), self.reference)

    def test_comparison_retains_unknown_missing_and_zero(self):
        changes = list(regression.compare({"x": [None, False], "y": None}, {"x": [0, 0]}))
        self.assertEqual([c["field"] for c in changes], ["x[0]", "x[1]", "y"])
        self.assertEqual(changes[-1]["after"], "<missing>")

    def test_case_exception_points_to_failed_turn(self):
        def interrupted(case, archive):
            yield "62", {"ok": True}
            raise ValueError("lost sample")

        case = dict(id="probe", run="15:48", first=62, last=64)
        archive = dict(run="unit", turns={"63": dict(game_s=512, action_line=11, telemetry_line=22)})
        with patch.object(regression, "replay_case", interrupted):
            rows, errors = regression.evaluate(case, archive, {"62": {"ok": True}})
        self.assertEqual(list(rows), ["62"])
        self.assertEqual(errors[0]["turn"], 63)
        self.assertIn("lost sample", errors[0]["error"])
