import json
import time
from dataclasses import replace
from pathlib import Path
from struct import unpack
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import END, MAGIC, ROW, decode, encode_view_request
from aoe2_pilot.adapters.aoe2.xs.observation.gather_after import gather_after_status, ready_gather_after
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import evaluate_pending_item, update_pending_items
from aoe2_pilot.adapters.aoe2.xs.observation.resource_depletion import tracked_resources
from aoe2_pilot.adapters.aoe2.xs.runtime.runner import play
from aoe2_pilot.adapters.aoe2.xs.trials.records import pending_items_history
from xs_fixtures import entity, sample


class GatherAfterTests(TestCase):
    def setUp(self):
        self.worker = entity(11, action=609, target=40)
        self.center = entity(10, "town_center")
        self.sheep = entity(40, "livestock", food=4)
        self.next_sheep = entity(41, "livestock", food=100)
        self.berries = entity(50, "berries", food=100)
        self.start = replace(sample(50, self.center, self.worker, self.sheep, self.next_sheep, self.berries),
                             age=0, view_scope="full", depleted_resource_ids=[])
        self.item = dict(status="active", purpose="接续采食", next_step="采完这批羊后采果",
                         review_if={"all": [dict(event="resources_depleted", targets=["F40", "F41"])]},
                         gather_after=dict(actors=[11], target="B50"))

    def test_xs_depletion_evidence_is_explicit_and_old_frames_still_decode(self):
        header = ROW.pack(MAGIC, 42, 50, 1, 6, 1000, 7, 8, 150, 50, 5000, 5000, 0, 6, END)
        marker = ROW.pack(MAGIC, 42, 50, 37, -1, *([0] * 9), END)
        depleted = ROW.pack(MAGIC, 42, 50, 37, 40, *([0] * 9), END)
        for rows, expected in (([], None), ([marker], []), ([marker, depleted], [40])):
            tail = ROW.pack(MAGIC, 42, 50, 8, 1 + len(rows), 7, 2, *([0] * 7), END)
            snapshot = decode(b"".join([header, *rows, tail]), 42)
            self.assertEqual(snapshot.depleted_resource_ids, expected)
        packet = encode_view_request(42, 7, tracked_resources=((40, "wood"), (41, "gold"), (42, "stone")))
        self.assertEqual(unpack("<13i", packet), (MAGIC, 42, 7, -2, END, 3, 40, 2, 41, 3, 42, 4, END))

    def test_remaining_and_unseen_sheep_both_hold_the_saved_order(self):
        answer = dict(action="observe", pending_items=[self.item])
        outdated, feedback = update_pending_items(answer, {}, (), 1, snapshot=replace(self.start, depleted_resource_ids=None))
        self.assertFalse(outdated)
        self.assertIn("新版 XS", feedback[0]["reason"])
        items, _ = update_pending_items(answer, {}, (), 1, snapshot=self.start)
        ident, item = next(iter(items.items()))
        part = replace(self.start, game_s=55, depleted_resource_ids=[40],
                       entities={41: self.next_sheep, 50: self.berries, 11: entity(11, action=609, target=41)})
        unknown = replace(part, game_s=56, entities={50: self.berries, 11: entity(11)})
        self.assertEqual(evaluate_pending_item(item, {}, part, ())["readings"][0]["remaining"], {"F41": 100})
        self.assertEqual(evaluate_pending_item(item, {}, unknown, ())["readings"][0]["remaining"], {"F41": None})
        done = replace(unknown, game_s=60, depleted_resource_ids=[40, 41])
        review = evaluate_pending_item(item, {}, done, ())
        reviews = {ident: review}
        self.assertEqual(ready_gather_after(items, reviews, done, done.entities, (), ()), ident)
        self.assertIsNone(ready_gather_after(items, reviews, done, {}, (), ()))
        self.assertIsNone(ready_gather_after({ident: dict(item, status="deferred")}, reviews, done, done.entities, (), ()))
        redirected = dict(action="gather", actors=[11], target=99, turn=3)
        self.assertEqual(gather_after_status(item, review, done, (), [redirected])["status"], "workers_reassigned")

    def test_site_members_keep_their_resource_types_and_require_each_object_to_be_depleted(self):
        wood = entity(52, "wood", wood=50)
        gold = entity(53, "gold", wood=200)
        stone = entity(54, "stone", food=250)
        mixed = replace(self.start, entities=self.start.entities | {52: wood, 53: gold, 54: stone})
        site = dict(site="known-site-40", source_ids=[40, 41, 52, 53, 54])
        request = dict(self.item, review_if={"all": [dict(event="resources_depleted", site=site["site"])]})
        items, _ = update_pending_items(dict(action="observe", pending_items=[request]), {}, (site,), 1, snapshot=mixed)
        item = next(iter(items.values()))
        self.assertEqual(tracked_resources(items), ((40, "food"), (41, "food"), (52, "wood"), (53, "gold"), (54, "stone")))
        partial = replace(mixed, game_s=51, entities={11: self.worker, 53: gold}, depleted_resource_ids=[40, 41, 52, 54])
        self.assertEqual(evaluate_pending_item(item, {}, partial, ())["readings"][0]["remaining"], {"G53": 200})
        hidden = replace(partial, game_s=52, entities={11: self.worker})
        self.assertEqual(evaluate_pending_item(item, {}, hidden, [partial])["status"], "unknown")
        gone = replace(hidden, game_s=53, depleted_resource_ids=[53])
        self.assertEqual(evaluate_pending_item(item, {}, gone, [partial, hidden])["status"], "met")

    def run_saved_gather(self, start, later, item):
        remaining = iter((start, *later))
        history = [replace(start, game_s=49, view_scope="baseline", depleted_resource_ids=None)]
        collector = Mock(token=42)

        def collect(**_):
            view = next(remaining)
            history.append(view)
            return view

        def send(output, collector, sequence, verb, decision, view, *, commands, turn, **_):
            commands.append(dict(decision, sequence=sequence, turn=turn, game_s=history[-1].game_s))
            return dict(previous_error=None, reason_code="gather_accepted", receipt_status="accepted")

        collector.request_view.side_effect = collect
        collector.samples.side_effect = lambda: list(history)
        model = Mock()
        model.ask.side_effect = [dict(action="observe", pending_items=[item]), dict(action="observe"), dict(action="observe")]
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture", foreground=True,
                                 client_origin=(0, 0), client_size=(800, 600))
        frame = (SimpleNamespace(frame_id="fixture"), Image.new("RGB", (800, 600)),
                 None, None, None, SimpleNamespace(window=window))
        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", return_value=frame),
              patch("aoe2_pilot.adapters.windows.capture.WindowCapture") as capture,
              patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.time.sleep"),
              patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.dispatch_command", side_effect=send) as dispatch):
            capture.return_value.resolve.return_value = window
            args = SimpleNamespace(build_dropoffs=False, feudal=True, output=Path(tmp), turns=4,
                                   model_seconds=4, map="arena")
            result = play(args, collector, model, start, time.monotonic() + 30, initial={11})
            journal = args.output / "actions.jsonl"
            self.assertTrue(journal.exists(), result["status"])
            events = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        return collector, model, dispatch, events

    def test_runner_sends_once_after_the_whole_berry_group_is_depleted(self):
        first_bush = dict(self.sheep, kind="berries")
        second_bush = dict(self.next_sheep, kind="berries")
        start = replace(self.start, entities=self.start.entities | {40: first_bush, 41: second_bush})
        item = dict(self.item, purpose="接续食物", next_step="这片采完后接手另一处",
                    review_if={"all": [dict(event="resources_depleted", targets=["B40", "B41"])]})
        partial = replace(start, game_s=55, depleted_resource_ids=[40],
                          entities={10: self.center, 11: entity(11, action=609, target=41),
                                    41: second_bush, 50: self.berries})
        done = replace(partial, game_s=60, depleted_resource_ids=[40, 41],
                       entities={10: self.center, 11: entity(11), 50: self.berries})
        focused = replace(done, game_s=61, view_scope="focused", depleted_resource_ids=None)
        arrived = replace(done, game_s=65, entities=done.entities | {11: entity(11, action=609, target=50)})
        collector, model, dispatch, events = self.run_saved_gather(start, (partial, done, focused, arrived), item)

        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[4]["target"], 50)
        self.assertEqual(dispatch.call_args.args[4]["actors"], [11])
        self.assertEqual(dispatch.call_args.args[5].snapshot.game_s, 60)
        self.assertEqual(model.ask.call_count, 3)
        self.assertEqual(collector.request_view.call_args_list[1].kwargs["tracked_resources"], ((40, "food"), (41, "food")))
        self.assertEqual(collector.request_view.call_args_list[3].kwargs["target"], 50)
        self.assertEqual(next(row for row in events if row.get("source") == "gather_after")["game_s"], 60)
        restored, _ = pending_items_history(events)
        self.assertEqual(next(iter(restored.values()))["gather_after"]["outcome"]["status"], "accepted")

    def test_building_completion_and_stock_checks_reuse_the_same_order(self):
        foundation = dict(entity(60, "mill"), build_points=5, required_points=35, hit_points=20, max_hit_points=600)
        start = replace(self.start, wood=50, entities=self.start.entities | {60: foundation})
        request = dict(self.item, next_step="磨坊完工、库存达到计划后安排采果",
                       review_if={"all": [dict(event="building_finished", target="M60"),
                                          dict(metric="wood_stock", op="gte", value=60)]})
        items, _ = update_pending_items(dict(action="observe", pending_items=[request]), {}, (), 1, snapshot=start)
        ident, item = next(iter(items.items()))
        self.assertFalse(tracked_resources(items))
        done = replace(start, game_s=53, wood=61, entities=start.entities | {60: dict(foundation, build_points=35)})
        before = evaluate_pending_item(item, {"wood": {"stock": 75}}, start, ())
        observed = evaluate_pending_item(item, {"wood": {"stock": 61}}, done, (start,))
        after_spending = evaluate_pending_item(item, {"wood": {"stock": 49}}, done, (start,))
        self.assertEqual(gather_after_status(item, before, start, (), ())["status"], "waiting_for_condition")
        self.assertEqual(ready_gather_after(items, {ident: observed}, done, done.entities, (), ()), ident)
        self.assertIsNone(ready_gather_after(items, {ident: after_spending}, done, done.entities, (), ()))
        partial = replace(start, game_s=52, wood=70)
        changed = replace(done, game_s=54, wood=49)
        later = replace(done, game_s=55, wood=70)
        collector, model, dispatch, events = self.run_saved_gather(start, (partial, done, changed, later), request)
        self.assertEqual(model.ask.call_count, 3)
        self.assertIsNone(collector.request_view.call_args_list[3].kwargs["target"])
        dispatch.assert_not_called()
        restored, _ = pending_items_history(events)
        outcome = next(iter(restored.values()))["gather_after"]["outcome"]
        self.assertEqual((outcome["status"], outcome["reason_code"]), ("not_sent", "gather_after_changed"))

    def test_old_sheep_order_uses_the_shared_condition_on_resume(self):
        old = dict(status="active", purpose="接续采食", next_step="采完这批羊再采果",
                   gather_after=dict(actors=[11], target=50, sources=[40, 41], since_turn=1))
        items, _ = pending_items_history([dict(event="pending_items", schema_version=3, items={"P1": old})])
        self.assertEqual(items["P1"]["review_if"], self.item["review_if"])
        self.assertNotIn("sources", items["P1"]["gather_after"])
        observed = replace(self.start, depleted_resource_ids=None, depleted_livestock_ids=[40, 41],
                           entities={11: self.worker, 50: self.berries})
        self.assertEqual(evaluate_pending_item(items["P1"], {}, observed, ())["status"], "met")

    def test_aoe2control_requires_a_confirmed_zero_reading(self):
        berries = dict(self.sheep, kind="berries")
        start = replace(self.start, backend="aoe2control", depleted_resource_ids=None,
                        entities=self.start.entities | {40: berries})
        item = dict(self.item, review_if={"all": [dict(event="resources_depleted", targets=["B40"])]})
        items, _ = update_pending_items(dict(action="observe", pending_items=[item]), {}, (), 1, snapshot=start)
        item = next(iter(items.values()))
        hidden = replace(start, game_s=51, entities={11: self.worker, 50: self.berries})
        zero = replace(hidden, game_s=52, entities=hidden.entities | {40: dict(berries, food=0.0)})
        self.assertEqual(evaluate_pending_item(item, {}, hidden, (start,))["status"], "unknown")
        self.assertEqual(evaluate_pending_item(item, {}, zero, (start, hidden))["status"], "met")
