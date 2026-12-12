import faulthandler
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import prepare_model_images
from aoe2_pilot.adapters.aoe2.xs.runtime.diagnostics import runner_diagnostics
from aoe2_pilot.adapters.aoe2.xs.runtime.runner import run
from xs_fixtures import entity, sample


def read_events(output):
    return [json.loads(line) for line in (output / "runner-diagnostics.log").read_text(encoding="utf-8").splitlines()]


class RunnerDiagnosticsTests(TestCase):
    def test_log_stays_open_and_appends_on_resume(self):
        with TemporaryDirectory() as folder:
            output = Path(folder)
            was_enabled = faulthandler.is_enabled()
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                with runner_diagnostics(output, resume=False) as record:
                    self.assertTrue(faulthandler.is_enabled())
                    record("capture_started", turn=68)
                    self.assertEqual(read_events(output)[-1]["event"], "capture_started")
                    raise RuntimeError("interrupted")
            self.assertEqual(faulthandler.is_enabled(), was_enabled)
            with runner_diagnostics(output, resume=True) as record:
                record("capture_completed", turn=69)
            self.assertEqual([(row["event"], row.get("resume"), row.get("turn")) for row in read_events(output)],
                             [("runner_started", False, None), ("capture_started", None, 68),
                              ("runner_started", True, None), ("capture_completed", None, 69)])

    def test_live_entry_records_each_reached_observation_stage(self):
        snapshot = replace(sample(26, entity(10, "town_center"), entity(11)), view_request=42)
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture",
                                 client_origin=(0, 0), client_size=(800, 600), foreground=True)
        expected = ["capture_started", "capture_completed", "encoding_completed"]
        for failure, reached in ((None, expected), ("capture", expected[:1]), ("encoding", expected[:2])):
            with self.subTest(failure=failure), TemporaryDirectory() as folder:
                output = Path(folder) / "run"
                args = SimpleNamespace(confirm_offline_single_player=True, resume=False, profile=Path(folder),
                                       output=output, map="early-economy", task_mode=True, build_dropoffs=False,
                                       feudal=False, turns=1, model_seconds=5, seconds=30, listen_wait=2, civ_id=None)
                collector = Mock(token=7)
                collector.wait.return_value = snapshot
                collector.samples.return_value = [snapshot]
                collector.request_view.return_value = snapshot
                stages_during_capture = []
                stages_at_model = []

                def observation_events():
                    return [row for row in read_events(output) if row.get("scope") == "observation"]

                def capture(*_, **__):
                    stages_during_capture.append([row["event"] for row in observation_events()])
                    if failure == "capture":
                        raise RuntimeError("fixture capture failure")
                    return (SimpleNamespace(frame_id="fixture"), Image.new("RGB", (800, 600)),
                            None, None, None, SimpleNamespace(window=window))

                def ask(**_):
                    stages_at_model.extend(row["event"] for row in observation_events())
                    return dict(action="observe")

                model = Mock()
                model.ask.side_effect = ask
                encoding_error = RuntimeError("fixture encoding failure") if failure == "encoding" else None
                with (patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.prepared_token", return_value=7),
                      patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.Collector") as collector_factory,
                      patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", side_effect=capture),
                      patch("aoe2_pilot.adapters.aoe2.xs.observation.turn_observation.prepare_model_images",
                            wraps=prepare_model_images, side_effect=encoding_error),
                      patch("aoe2_pilot.adapters.aoe2.xs.observation.task_result.read_text_lines", return_value=()),
                      patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.time.sleep"),
                      patch("builtins.print")):
                    collector_factory.return_value.__enter__.return_value = collector
                    self.assertEqual(run(args, model_factory=lambda: model), 1)

                rows = observation_events()
                self.assertEqual([row["event"] for row in rows], reached)
                self.assertEqual(stages_during_capture[0], ["capture_started"])
                self.assertEqual(stages_at_model, expected if failure is None else [])
                self.assertTrue(all((row["turn"], row["game_s"], row["view_request"]) == (1, 26, 42) for row in rows))
                self.assertTrue(all(row["frame"] == "fixture" for row in rows[1:]))
                if failure:
                    result = json.loads((output / "result.json").read_text(encoding="utf-8"))
                    self.assertIn(f"fixture {failure} failure", result["status"])
                else:
                    timings = rows[-1]["processing_ms"]
                    self.assertEqual(set(timings), {"annotation_ms", "economy_ms", "task_panel_ms",
                                                    "resize_ms", "palette_ms", "png_ms"})
                    self.assertTrue(all(elapsed >= 0 for elapsed in timings.values()))
