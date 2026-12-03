from dataclasses import replace
import unittest
from unittest.mock import patch

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import occupied_tiles, resolve_build_site
from aoe2_pilot.adapters.aoe2.xs.trials.placement_feedback import pending_duplicate, placement_constraints
from aoe2_pilot.adapters.aoe2.xs.trials.placement_feedback import placement_history, recent_placements, summarize_placements
from xs_fixtures import entity, sample


class PlacementFeedbackTests(unittest.TestCase):
    def test_pending_footprints_outside_summary_are_still_reserved(self):
        orders = [dict(action="build", building="farm", point=[index, 8.5], actors=[21], game_s=10 + index)
                  for index in (6, 10, 14)]
        current = sample(25, entity(21))
        history = placement_history(current, [], orders)
        recent = summarize_placements(history)
        pending = [row for row in history if row["state"] == "sent_pending"]
        self.assertNotIn((6, 8), occupied_tiles(current, recent))
        self.assertIn((6, 8), occupied_tiles(current, placement_constraints(recent, pending, [])))

    def test_batch_reserves_accepted_plots_even_with_foundation_in_newer_sample(self):
        center = entity(10, "town_center", position=(20, 20, 0))
        observed = replace(sample(10, center, entity(21), entity(22), entity(23), wood=200), camera=(20, 20, 0))
        size = (1280, 720)
        def resolve(worker, reservations=()):
            return resolve_build_site(dict(action="build", building="farm", site="T10", actors=[worker]),
                                      observed.entities, observed, size, {}, reservations)

        first = dict(resolve(21), game_s=11)
        foundation = dict(entity(41, "farm", position=(*first["point"], 0)), build_points=0,
                          required_points=15, hit_points=1, max_hit_points=480)
        fresh = replace(observed, game_s=11, entities={**observed.entities, 41: foundation})
        recent = recent_placements(fresh, [observed], [first])
        self.assertEqual(recent[0]["state"], "foundation_seen")
        self.assertEqual(resolve(22, recent)["point"], first["point"])
        sent = [first]
        for worker in (22, 23):
            constraints = placement_constraints(recent, [], sent)
            decision = resolve(worker, constraints)
            self.assertEqual(decision["actors"], [worker])
            self.assertEqual(decision["site_grounding"]["site"], 10)
            tiles = occupied_tiles(observed, [dict(state="sent_pending", **decision)]) - occupied_tiles(observed)
            self.assertTrue(tiles.isdisjoint(occupied_tiles(observed, constraints)))
            sent.append(decision)

        with patch("aoe2_pilot.adapters.aoe2.xs.actions.build_site.nearby_points", return_value=[first["point"]]):
            with self.assertRaises(ActionCheckError) as rejected:
                resolve(22, placement_constraints(recent, [], [first]))
            self.assertEqual(rejected.exception.reason_code, "no_clear_site")
            self.assertEqual(rejected.exception.details["dropoff_id"], 10)

    def test_failed_dropoff_stays_visible_after_many_newer_farm_attempts(self):
        camp = dict(action="build", building="lumber_camp", point=[7.5, 8], actors=[21], game_s=10,
                    resource_position=[7.5, 8.5], visible_group=[71, 72])
        farms = [dict(action="build", building="farm", point=[index, 8], actors=[21], game_s=20 + index)
                 for index in range(8, 14)]
        worker = entity(21, action=613, position=(4, 4, 0))
        feedback = recent_placements(sample(60, worker), [], [camp, *farms])
        self.assertEqual(len(feedback), 4)
        self.assertEqual(feedback[0]["building"], "lumber_camp")
        self.assertEqual(feedback[0]["state"], "no_foundation_seen")
        self.assertEqual(feedback[0]["resource_anchor_distance"], 0.5)
        self.assertEqual(feedback[0]["nearby_visible_resources"], 2)

    def test_retries_share_a_tile_and_latest_retry_gets_its_own_wait(self):
        first = dict(action="build", building="house", point=[7.5, 8.5], actors=[21], game_s=10)
        retry = dict(first, point=[7, 8], game_s=28)
        worker = entity(21, action=613, position=(4, 4, 0))
        before, recent = sample(11, worker), sample(30, worker)
        pending = recent_placements(before, [], [first])[0]
        self.assertEqual(pending["state"], "sent_pending")
        feedback = recent_placements(recent, [before], [first, retry])[0]
        self.assertEqual((feedback["state"], feedback["attempts"], feedback["checked_attempts"]),
                         ("sent_pending", 2, 1))
        self.assertEqual(pending_duplicate(recent, [before], [first, retry], first), feedback)
        self.assertIsNone(pending_duplicate(recent, [before], [first, retry], dict(first, point=[8, 8])))
        self.assertIsNone(pending_duplicate(sample(46, worker), [recent], [first, retry], first))

    def test_continuing_a_foundation_is_not_a_pending_placement(self):
        continuation = dict(action="continue_build", building="house", target=47, actors=[21], game_s=10)
        new_house = dict(action="build", building="house", point=[7, 8], actors=[21], game_s=12)
        current = sample(13, entity(21))
        self.assertIsNone(pending_duplicate(current, [], [continuation], new_house))
        initial = dict(new_house, game_s=11)
        self.assertEqual(pending_duplicate(current, [], [continuation, initial], new_house)["state"], "sent_pending")

    def test_existing_building_is_not_proof_and_new_foundation_is_preserved(self):
        order = dict(action="build", building="house", point=[7.5, 8.5], actors=[21], game_s=10)
        house = dict(entity(41, "house", position=(7, 8, 0)), build_points=20, required_points=20,
                     hit_points=550, max_hit_points=550)
        before, after = sample(9, house), sample(30, house)
        self.assertEqual(recent_placements(after, [before], [order])[0]["state"], "no_foundation_seen")
        started = sample(11, dict(house, id=42, build_points=0, hit_points=1))
        self.assertEqual(recent_placements(sample(30), [before, started], [order])[0]["state"],
                         "foundation_seen")
        finished = sample(20, dict(house, id=42))
        self.assertEqual(recent_placements(sample(30), [before, started, finished], [order])[0]["state"],
                         "completed")

    def test_rebuilt_farm_reports_the_new_foundation_and_its_completion(self):
        old_order = dict(action="build", action_id="1.1", sequence=1, building="farm",
                         point=[7.5, 8.5], actors=[21], game_s=10)
        rebuilt = dict(old_order, action_id="9.1", sequence=2, actors=[22], game_s=40)
        old_farm = dict(entity(41, "farm", position=(7.5, 8.5, 0)), build_points=15,
                        required_points=15, hit_points=480, max_hit_points=480)
        samples = [sample(20, old_farm), sample(39)]
        worker = entity(22, action=602, target=42)
        waiting = sample(40, worker)
        pending, = placement_history(waiting, samples, [old_order, rebuilt])
        self.assertEqual((pending["action_id"], pending["state"]), ("9.1", "sent_pending"))
        self.assertNotIn("structure_id", pending)
        self.assertEqual(pending_duplicate(waiting, samples, [old_order, rebuilt], rebuilt), pending)

        foundation = sample(41, worker, dict(old_farm, id=42, build_points=0, hit_points=1))
        complete = sample(56, dict(old_farm, id=42))
        for current, state in ((foundation, "foundation_seen"), (complete, "completed")):
            with self.subTest(state=state):
                record, = placement_history(current, [*samples, foundation], [old_order, rebuilt])
                self.assertEqual((record["sequence"], record["structure_id"], record["state"]), (2, 42, state))

    def test_a_same_second_sample_with_an_earlier_receipt_is_preexisting(self):
        order = dict(action="build", building="farm", point=[7.5, 8.5], actors=[21], sequence=2, game_s=40)
        old = dict(entity(41, "farm", position=(7.5, 8.5, 0)), build_points=15,
                   required_points=15, hit_points=480, max_hit_points=480)
        before = sample(40, old, receipt={"sequence": 1})
        after = sample(41, old, receipt={"sequence": 2})
        record, = placement_history(after, [before], [order])
        self.assertEqual(record["state"], "sent_pending")
        self.assertNotIn("structure_id", record)

    def test_builder_working_on_another_structure_does_not_extend_old_wait(self):
        order = dict(action="build", action_id="24.1", sequence=17, building="mill",
                     point=[8, 8], actors=[21], game_s=10)
        house = dict(entity(41, "house", position=(18, 18, 0)), build_points=8, required_points=20)
        worker = entity(21, action=602, target=41)
        feedback, = recent_placements(sample(90, worker, house), [], [order])
        self.assertEqual(feedback["state"], "no_foundation_seen")
        self.assertEqual(feedback["builder_other_structure_id"], 41)
        self.assertEqual((feedback["action_id"], feedback["sequence"]), ("24.1", 17))

    def test_completed_dropoff_reports_delivery_separately_and_preserves_chosen_area(self):
        order = dict(action="build", building="mill", point=[20, 20], actors=[21], game_s=10,
                     site_grounding=dict(site="F1", region=[21.5, 21.5], stock="food", source_ids=[45]))
        tc = entity(10, "town_center", position=(10, 10, 0))
        mill = dict(entity(41, "mill", position=(20, 20, 0)), build_points=35, required_points=35)
        worker = entity(21, food=10, target=45, position=(20, 21, 0))
        first = sample(30, tc, mill, worker, food=100)
        waiting = recent_placements(first, [], [order])[0]
        self.assertEqual(waiting["state"], "completed")
        self.assertIsNone(waiting["delivery"])
        delivery = sample(31, tc, mill, dict(worker, food=0), food=110)
        confirmed = recent_placements(delivery, [first], [order])[0]
        self.assertEqual(confirmed["location"], {"site": "F1", "region": [21.5, 21.5]})
        self.assertEqual(confirmed["delivery"], {"resource": "food", "worker_id": 21, "game_s": 31})
