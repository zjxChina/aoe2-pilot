import unittest

from aoe2_pilot.adapters.aoe2.xs.trials.placement_feedback import pending_duplicate, recent_placements
from xs_fixtures import entity, sample


class PlacementFeedbackTests(unittest.TestCase):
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
