from dataclasses import replace
import json
import unittest

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.observation.economy_knowledge import knowledge_choice, load_economy_knowledge, select_economy_cards
from aoe2_pilot.adapters.aoe2.xs.observation.resource_report import dropoff_comparisons, dropoff_focus
from aoe2_pilot.adapters.aoe2.xs.observation.farm_work import farm_assignments
from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import feudal_prompt
from aoe2_pilot.adapters.aoe2.xs.observation.food_transition import food_context, food_continuity, food_status
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import update_pending_items
from aoe2_pilot.adapters.aoe2.xs.observation.resource_ledger import resource_ledger
from aoe2_pilot.adapters.aoe2.xs.observation.prompt_context import OBJECT_COLUMNS
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import describe_feudal_turn, observe_turn
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from
from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.observation.work_continuity import food_handoffs
from aoe2_pilot.adapters.aoe2.xs.observation.workforce import dispatch_descriptions, resource_allocation, workforce_context
from xs_fixtures import entity, sample


def full(second, *entities, food=25):
    return replace(sample(second, *entities, food=food), view_scope="full")


class FoodTransitionTests(unittest.TestCase):
    def test_new_mill_handoff_refers_to_the_service_area_and_actual_structure(self):
        order = dict(action="build", building="mill", target=68, resource="berries", game_s=20,
                     actors=[11], sequence=4, point=[20, 20])
        site = dict(sequence=4, state="foundation_seen", structure_id=73, service_source_ids=[62, 63])
        handoff, = food_handoffs(full(22), (), [order], [site])
        self.assertNotIn("target", handoff)
        self.assertEqual(handoff["source_ids"], [62, 63])
        self.assertEqual(handoff["structure_id"], 73)

    def test_unattended_carcasses_require_a_current_positive_dead_reading(self):
        empty_job = dict(entity(61, "livestock", food=83), life_state="dead")
        staffed = dict(entity(62, "livestock", food=48), life_state="dead")
        live = dict(entity(63, "livestock", food=100), life_state="alive")
        unknown = entity(64, "livestock", food=100)
        depleted = dict(entity(65, "livestock", food=0), life_state="dead")
        worker = entity(11, action=613, target=62)
        view = observe_turn(full(20, empty_job, staffed, live, unknown, depleted, worker),
                            Image.new("RGB", (1616, 909)), (), {11}, (), feudal_trial=True, map_actions=True)
        facts = food_continuity(view.snapshot, view.descriptions)
        self.assertEqual(facts["unattended_carcasses"], [dict(target="F61", remaining=83)])

    def test_new_food_handoff_requires_loading_and_delivering_from_the_new_source(self):
        center = entity(10, "town_center")
        berries = entity(62, "berries", food=125)
        worker = entity(11, target=62, food=8)
        order = dict(action="gather", action_id="4.1", resource="berries", target=62, actors=[11], game_s=20)
        started = full(20, center, berries, worker)
        old_unloaded = full(21, center, berries, dict(worker, target=10, secondary_target=62, food=0), food=33)
        arrived = full(22, center, berries, dict(worker, food=0), food=33)
        harvesting = full(23, center, berries, dict(worker, food=3), food=36)
        unloaded = full(24, center, berries, dict(worker, target=10, food=0), food=39)
        history = [started, old_unloaded, arrived, harvesting, unloaded]
        for current in history[:-1]:
            row, = food_handoffs(current, history, [order], [])
            self.assertEqual(row["state"], "awaiting_first_delivery")
        row, = food_handoffs(unloaded, history, [order], [])
        self.assertEqual(row["state"], "first_delivery_observed")
        self.assertEqual(row["first_delivery"], dict(worker_id=11, game_s=24, building_id=10,
                                                     source_id=62, source_kind="berries"))

    def test_food_handoff_preserves_unknown_sources_and_offers_current_food(self):
        old = entity(60, "livestock", food=20)
        empty = entity(61, "livestock", food=0)
        berries = entity(62, "berries", food=125)
        hunt = dict(entity(63, "hunt", food=340), predator=True, life_state="alive")
        center = entity(10, "town_center")
        delivering = dict(entity(11, target=10, action=609, food=7), secondary_target=60)
        stalled = entity(12, target=61, action=609)
        before = full(10, old, dict(empty, food=4), center, delivering, stalled)
        current = full(11, empty, berries, hunt, center, delivering, stalled)
        samples = [before, current]
        view = observe_turn(current, Image.new("RGB", (800, 600)), samples, {11, 12}, (),
                            feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, samples, (), (), {}, None, post_feudal=False)
        continuity = context.food["continuity"]
        self.assertIsNone(continuity["current_work"]["F60"]["remaining"])
        self.assertEqual(continuity["current_work"]["F60"]["returning_worker_ids"], [11])
        self.assertEqual(continuity["current_work"]["F61"]["remaining"], 0)
        self.assertEqual(continuity["confirmed_recently_depleted"], ["F61"])
        self.assertEqual(continuity["current_targets"], {"berries": ["B62"]})
        self.assertEqual(continuity["retaliating_hunt_targets"], ["D63"])
        prompt = feudal_prompt(current, (), {}, view.descriptions, None, food_transition=context.food)
        self.assertIn('"food_continuity"', prompt)
        self.assertIn("已可采的食物和独立建造可以同批下令", prompt)

    def test_food_choices_distinguish_retaliation_depletion_and_unseen_targets(self):
        live = dict(entity(42, "hunt", food=380), predator=True, life_state="alive")
        carcass = dict(live, id=43, life_state="dead")
        old = entity(44, "berries", food=100)
        unseen = dict(old, id=45)
        hunter = entity(11, target=43, action=609, food=8)
        now = full(11, live, carcass, dict(old, food=0), hunter)
        known = food_context(now, [full(10, old, unseen)], [], {42, 43})["food_choices"]
        self.assertEqual([row["target"] for row in known["hunt_with_retaliation_risk"]], ["D42"])
        self.assertEqual([row["target"] for row in known["ordinary_targets"]], ["D43"])
        self.assertEqual(known["ordinary_targets"][0]["worker_ids"], [11])
        self.assertEqual(known["ordinary_targets"][0]["life_state"], "dead")
        self.assertTrue(known["hunt_with_retaliation_risk"][0]["can_retaliate"])
        self.assertEqual(known["confirmed_depleted"], ["B44"])

    def test_livestock_choices_put_carcasses_first_and_keep_unknown_state(self):
        live = entity(60, "livestock", food=100)
        legacy_carcass = entity(61, "livestock", food=76)
        unknown = entity(62, "livestock", food=100)
        new_carcass = dict(entity(63, "livestock", food=100), life_state="dead")
        depleted = dict(entity(64, "livestock", food=0), life_state="dead")
        worker = entity(11, target=61, action=609)
        before = replace(full(10, live, legacy_carcass, unknown), owned_livestock={
            60: live, 61: dict(legacy_carcass, food=100), 62: unknown,
        })
        now = replace(full(11, live, legacy_carcass, unknown, new_carcass, depleted, worker),
                      owned_livestock={60: live})
        choices = food_context(now, [before], [], {60, 61, 62, 63, 64})["food_choices"]["ordinary_targets"]
        self.assertEqual([(row["target"], row["life_state"], row["remaining"]) for row in choices],
                         [("F61", "dead", 76), ("F63", "dead", 100), ("F60", "alive", 100), ("F62", "unknown", 100)])
        self.assertEqual(choices[0]["worker_ids"], [11])

    def test_unknown_food_preserves_last_known_site_until_actual_depletion(self):
        worker = entity(11, target=44, action=609)
        berries = entity(44, "berries", food=20)
        before = replace(full(10, berries, worker), view_request=1)
        now = replace(full(11, dict(berries, food=-1), worker), view_request=2)
        later_view = replace(full(11, dict(berries, food=72), worker), view_request=3)
        samples = [before, now, later_view]
        context = food_context(now, samples, [], {44})
        self.assertEqual(context["food_choices"]["confirmed_depleted"], [])
        self.assertEqual(context["food_choices"]["ordinary_targets"], [])
        site, = context["berry_sites"]
        self.assertEqual(site["last_seen_game_s"], 10)
        self.assertFalse(site["currently_actionable"])
        image = Image.new("RGB", (800, 600))
        view = observe_turn(now, image, samples, {11}, (), feudal_trial=True, map_actions=True)
        self.assertEqual(view.worker_jobs[11]["source_status"], "source_unconfirmed")
        turn = describe_feudal_turn(view, samples, (), (), {}, None, post_feudal=False)
        task_site, = turn.allocation["resource_report"]["food"]["sites"]
        self.assertEqual((task_site["last_seen_remaining"], task_site["current_remaining"]), (20, None))
        depleted = full(12, dict(berries, food=0), worker)
        known = food_context(depleted, samples, [], {44})
        self.assertEqual(known["food_choices"]["confirmed_depleted"], ["B44"])
        self.assertEqual(known["berry_sites"], [])

    def test_recent_remaining_uses_same_target_and_fresh_full_views(self):
        sheep = entity(60, "livestock", food=49)
        berries = entity(61, "berries", food=125)
        worker = entity(11, target=60, action=609)
        first = full(287, sheep, worker)
        second = full(299, dict(sheep, food=37), worker)
        compact = replace(full(305, dict(sheep, food=0), worker), view_scope="compact")
        now = full(308, dict(sheep, food=28), berries, worker)
        future = full(319, dict(sheep, food=9), berries, worker)
        samples = [first, second, compact, now, future]

        trends = food_context(now, samples, [], {60, 61})["remaining_trends"]
        self.assertEqual(trends["F60"], dict(current_remaining=28, trend="decreasing", observed_change=-21,
                                             readings=[dict(game_s=287, remaining=49),
                                                       dict(game_s=299, remaining=37),
                                                       dict(game_s=308, remaining=28)]))
        self.assertEqual(trends["B61"], dict(current_remaining=125, trend="unknown",
                                             readings=[dict(game_s=308, remaining=125)]))

        hidden = full(330, berries, dict(worker, target=-1))
        trends = food_context(hidden, samples, [], {61})["remaining_trends"]
        self.assertEqual(trends["F60"], dict(current_remaining=None, trend="unknown",
                                             readings=[dict(game_s=308, remaining=28),
                                                       dict(game_s=319, remaining=9)]))
        empty = full(330, dict(sheep, food=0), berries, worker)
        trends = food_context(empty, samples, [], {61})["remaining_trends"]
        self.assertEqual(trends["F60"]["current_remaining"], 0)
        self.assertEqual(trends["F60"]["trend"], "decreasing")

    def test_farm_gather_uses_newest_occupation_and_rejects_multiple_workers(self):
        farm = dict(entity(45, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        worker, farmer = entity(21), entity(22, target=45)
        open_view = full(10, farm, worker, entity(22))
        occupied = full(11, farm, worker, farmer)
        order = dict(action="gather", target=45, actors=[21])
        self.assertEqual(command_from(order, open_view, open_view), 1)
        with self.assertRaisesRegex(ValueError, "农田 45 已有村民 22"):
            command_from(order, open_view, occupied)
        with self.assertRaisesRegex(ValueError, "一次只能安排一名村民"):
            command_from(dict(order, actors=[21, 22]), open_view, open_view)
        incomplete = full(11, dict(farm, build_points=0, hit_points=1), worker)
        with self.assertRaisesRegex(ValueError, "尚未完工"):
            command_from(order, open_view, incomplete)

        center = entity(10, "town_center")
        delivering = full(11, center, farm, worker, dict(farmer, target=10, food=10))
        assignments = farm_assignments(delivering, occupied)
        self.assertEqual(assignments[45], dict(state="uncertain", workers=[], possible_workers=[22]))
        with self.assertRaisesRegex(ValueError, "无法确认空置"):
            command_from(order, occupied, delivering)

    def test_farm_rejection_reports_the_observed_target_state(self):
        farm = dict(entity(45, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        worker = entity(21)
        occupied = full(10, farm, worker, entity(22, target=45))
        building = full(10, dict(farm, build_points=2, hit_points=10), worker)
        answer = dict(action="gather", actors=[21], target="P45")
        for snapshot, code in ((occupied, "farm_occupied"), (building, "farm_under_construction")):
            with self.subTest(code=code):
                with self.assertRaises(ActionCheckError) as rejected:
                    parse_decision(answer, snapshot.entities, feudal=True, farm_states=farm_assignments(snapshot))
                self.assertEqual(rejected.exception.reason_code, code)
                self.assertEqual(rejected.exception.details["farm"]["id"], 45)

    def test_farm_action_takes_one_villager_and_only_an_offered_farm(self):
        farm = dict(entity(45, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        view = full(10, farm, entity(21), entity(22))
        answer = dict(action="assign_farm", actor=21, target="P45")
        gather = dict(action="gather", actors=[21], target="P45")
        prompt = feudal_prompt(view, [], {}, [], None, farm_targets=("P45",))
        self.assertIn('派村民耕田也用 gather', prompt)
        self.assertIn('"farm_targets": ["P45"]', prompt)
        self.assertNotIn('"farm_targets":', feudal_prompt(view, [], {}, [], None))
        for action in (answer, gather):
            with self.subTest(action=action["action"]):
                with self.assertRaisesRegex(ValueError, "没有可接手的空田"):
                    parse_decision(action, view.entities, feudal=True)
                with self.assertRaisesRegex(ValueError, "从本轮 farm_targets"):
                    parse_decision(action, view.entities, feudal=True, farm_targets=("P46",))
        with self.assertRaisesRegex(ValueError, "指定一名"):
            parse_decision(dict(answer, actor=[21, 22]), view.entities, feudal=True, farm_targets=("P45",))
        with self.assertRaisesRegex(ValueError, "指定一名"):
            parse_decision(dict(action="gather", actors=[21, 22], target="P45"), view.entities, feudal=True)
        with self.assertRaisesRegex(ValueError, "resource"):
            parse_decision(dict(gather, resource="wood"), view.entities, feudal=True, farm_targets=("P45",))
        decision = parse_decision(answer, view.entities, feudal=True, farm_targets=("P45",))
        self.assertEqual(decision["actors"], [21])
        self.assertEqual(parse_decision(dict(gather, resource="food"), view.entities, feudal=True,
                                        farm_targets=("P45",)), decision)
        self.assertEqual(command_from(decision, view, view), 1)

    def test_current_source_interruption_is_visible_even_if_older_food_was_delivered(self):
        worker, berry = entity(21), entity(45, "berries", food=10)
        before = replace(full(100, dict(worker, food=10, target=45), berry, food=380), age=0)
        delivery = replace(full(101, worker, berry, food=390), age=0)
        now = replace(full(120, worker, food=390), age=0)
        history = [before, delivery]
        foods = food_context(now, history, [], set())
        allocation = resource_allocation(workforce_context(now, history), resource_ledger(now, history, []), [])
        summary = food_status(foods, allocation)
        self.assertGreater(summary["net_change"], 0)
        self.assertFalse(summary["active_food_work_seen"])

    def test_model_plan_is_visible_after_temporary_actions_and_can_be_cleared(self):
        plan = dict(status="deferred", purpose="恢复采食", next_step="核对田位",
                    review_if={"all": [dict(metric="farm_wood_shortfall", op="lte", value=0)]})
        saved, _ = update_pending_items(dict(action="gather", pending_items=[plan]), {}, (), 1)
        ident, = saved
        for turn, action in enumerate(("build", "camera", "observe"), 2):
            saved, feedback = update_pending_items(dict(action=action), saved, (), turn)
            self.assertEqual(feedback, [])
        self.assertEqual(saved, {ident: plan})
        unchanged, feedback = update_pending_items(dict(pending_items=[dict(status="active", purpose="未写完")]),
                                                   saved, (), 5)
        self.assertEqual((unchanged, feedback[0]["status"]), (saved, "invalid"))
        prompt = feudal_prompt(full(20), [], {}, [], None, pending_items=[dict(plan, id=ident)])
        self.assertIn(plan["next_step"], prompt)
        closed, _ = update_pending_items(dict(pending_items=[dict(id=ident, status="closed", reason="已有食物来源")]),
                                         saved, (), 6)
        self.assertEqual(closed, {})

    def test_arrival_and_discovery_are_independent_and_berry_site_survives_view_change(self):
        scout = entity(31, "scout", position=(5, 5, 0))
        order = dict(action="scout", target=31, game_s=4, start=[5, 5], point=[8, 5])
        start = full(3, scout)
        arrived = full(8, dict(scout, position=(8, 5, 0)))
        checked = food_context(arrived, [start], [order], set())
        self.assertEqual(checked["last_scout"]["state"], "arrived")
        self.assertEqual(checked["last_scout"]["food_result"], "no_new_food_in_checked_view")

        berry = entity(45, "berries", food=125, position=(9, 7, 0))
        discovery = full(9, dict(scout, position=(8, 5, 0)), berry)
        current = food_context(discovery, [start, arrived], [order], {45})
        self.assertEqual(current["last_scout"]["food_result"], "new_food_seen_near_scout")
        self.assertEqual(current["actionable_wild_food"]["berries"]["remaining"], 125)
        continued = replace(full(11, scout), camera=(40, 40, 0))
        recalled = food_context(continued, [start, arrived, discovery], [order], set())
        self.assertEqual(recalled["berry_sites"][0]["last_seen_game_s"], 9)
        self.assertFalse(recalled["berry_sites"][0]["currently_actionable"])
        self.assertEqual(recalled["actionable_wild_food"]["berries"]["targets"], 0)
        depleted = full(12, scout, dict(berry, food=0))
        self.assertEqual(food_context(depleted, [discovery, continued], [order], set())["berry_sites"], [])

    def test_economy_cards_follow_model_intent_and_explicit_requests(self):
        knowledge = load_economy_knowledge()
        cases = (
            (None, None, ("economy-allocation",)),
            ({"action": "train"}, None, ("economy-allocation", "villager-production")),
            ({"action": "observe", "knowledge_card": "villager-production"}, None,
             ("economy-allocation", "villager-production")),
            ({"action": "build", "building": "lumber_camp"}, None,
             ("economy-allocation", "wood-income", "resource-dropoff", "building-layout")),
            ({"action": "build", "building": "mining_camp", "resource": "gold"}, None,
             ("economy-allocation", "gold-income", "resource-dropoff", "building-layout")),
            ({"action": "build", "building": "farm"}, None,
             ("economy-allocation", "food-income", "building-layout")),
            ({"action": "gather", "resource": "stone"}, None, ("economy-allocation", "stone-income")),
            ({"action": "camera", "action_id": "7.1"}, {"7.1": "berries"},
             ("economy-allocation", "food-income", "find-food-xs")),
            ({"action": "observe", "action_id": "7.1"}, {"7.1": "berries"}, ("economy-allocation",)),
            ({"action": "gather", "resource": "farm"}, None, ("economy-allocation", "food-income")),
            ({"action": "observe", "knowledge_card": "gold-income"}, None,
             ("economy-allocation", "gold-income")),
            ({"action": "gather", "resource": {}, "knowledge_card": "../private"}, None,
             ("economy-allocation",)),
        )
        for choice, intent, expected in cases:
            with self.subTest(choice=choice, intent=intent):
                cards = select_economy_cards(choice, search_by_action=intent)
                self.assertEqual(cards, expected)
                prompt = feudal_prompt(full(9), [], {}, [], None,
                                       references=tuple(knowledge[card] for card in cards))
                for card, body in knowledge.items():
                    self.assertTrue(body)
                    self.assertEqual(body in prompt, card in cards)

    def test_linked_search_controls_automatic_cards_and_explicit_requests_still_work(self):
        answer = dict(action="camera", search_for="wood", site="berries-44")
        parsed = dict(action="camera", action_id="7.1", site="berries-44")
        choice = knowledge_choice(answer, parsed)
        self.assertEqual(select_economy_cards(choice), ("economy-allocation",))
        linked = {"7.1": "berries"}
        self.assertEqual(select_economy_cards(choice, search_by_action=linked),
                         ("economy-allocation", "food-income", "find-food-xs"))
        explicit = knowledge_choice(dict(answer, knowledge_card="stone-income"), parsed)
        self.assertIn("stone-income", select_economy_cards(explicit, search_by_action=linked))

    def test_wood_site_comparison_gets_references_before_the_first_build_decision(self):
        camera = {"action": "camera", "site": "forest-1"}
        forest = dict(site="forest-1", tile=[31, 40], camera_action=camera, known_resources=22,
                      last_seen_remaining=1900, sighting_game_s=[55, 75])
        same_area = dict(forest, site="forest-2", tile=[18, 20], camera_action=dict(camera, site="forest-2"))
        report = {"wood": {"sites": [same_area, forest]}}
        area = dict(site="W1", tile=[18, 19], worker_ids=[1], current_resource_ids=[11, 12],
                    current_resource_remaining={"wood": 170}, nearest_dropoff={"straight_tiles": 4.7})
        focus = dropoff_focus(report, {"wood": area})
        self.assertEqual(select_economy_cards({"action": "observe"}, dropoff_resources=focus),
                         ("economy-allocation", "wood-income", "resource-dropoff"))
        comparisons = dropoff_comparisons(report, {"wood": area}, focus)
        self.assertEqual(comparisons["wood"]["current_delivery"][0]["confirmed_remaining"], {"wood": 170})
        self.assertEqual(comparisons["wood"]["can_recheck"], [dict(
            site="forest-1", last_seen_sources=22, last_seen_remaining=1900, last_seen_game_s=75,
            camera_action=camera)])
        prompt = feudal_prompt(full(9), [], {}, [], None, dropoff_comparisons=comparisons,
                               allocation={"resource_report": report}, wood_area=area)
        self.assertIn('"site": "forest-1"', prompt)
        self.assertLess(prompt.index("可回查的资源区"), prompt.index("当前对象"))
        encoded_comparison = prompt.split("\n交付点比较：", 1)[1].splitlines()[0]
        self.assertEqual(json.loads(encoded_comparison)["wood"]["can_recheck"], [dict(
            site="forest-1", last_seen_sources=22, camera_action=camera)])
        self.assertIn(json.dumps(camera), prompt)
        self.assertEqual(comparisons["wood"]["can_recheck"][0]["camera_action"], camera)

    def test_standard_prerequisites_are_supplied_by_a_knowledge_card(self):
        self.assertNotIn("feudal-prerequisites", select_economy_cards())
        self.assertIn("feudal-prerequisites", select_economy_cards(research_not_ready=True))
        card = load_economy_knowledge()["feudal-prerequisites"]
        self.assertIn("两种不同类型", card)
        self.assertIn("磨坊、伐木场、采矿场和兵营", card)

    def test_long_delivery_keeps_the_area_currently_being_worked(self):
        camera = {"action": "camera", "site": "forest-4536"}
        forest = dict(site="forest-4536", tile=[58.5, 136.5], camera_action=camera, known_resources=42,
                      last_seen_remaining=3879, sighting_game_s=[1164, 1716])
        delivery = dict(id=11164, kind="lumber_camp", straight_tiles=15.9, game_s=1740)
        area = dict(site="W1", tile=[57.5, 133.5], worker_ids=list(range(10)),
                    current_resource_ids=[], current_resource_remaining={}, confirmed_delivery=delivery)
        report = {"wood": {"sites": [forest]}}
        comparisons = dropoff_comparisons(report, {"wood": area}, dropoff_focus(report, {"wood": area}))
        work = comparisons["wood"]["current_delivery"][0]
        self.assertEqual(work["workers_on_site"], 10)
        self.assertEqual(work["dropoff"], delivery)
        self.assertEqual(work["distance_basis"], "observed_delivery")
        self.assertIsNone(work["confirmed_remaining"])
        self.assertEqual(work["nearby_resource_site"]["camera_action"], camera)
        self.assertNotIn("can_recheck", comparisons["wood"])

    def test_nearby_town_center_is_not_a_long_wood_delivery(self):
        area = dict(site="W1", tile=[42.5, 140.5], worker_ids=[11, 12], current_resource_ids=[13, 14],
                    current_resource_remaining={"wood": 199},
                    nearest_dropoff={"id": 10, "kind": "town_center", "straight_tiles": 6.0})
        report = {"wood": {"sites": []}}
        self.assertEqual(dropoff_focus(report, {"wood": area}), set())
        work = dropoff_comparisons(report, {"wood": area}, set())["wood"]["current_delivery"][0]
        self.assertEqual(work["dropoff"], area["nearest_dropoff"])
        self.assertEqual(work["distance_basis"], "nearest_estimate")

    def test_research_budget_does_not_change_delivery_review_for_any_stock(self):
        buildings = {"food": "mill", "wood": "lumber_camp", "gold": "mining_camp", "stone": "mining_camp"}
        report = {stock: {"sites": []} for stock in buildings}
        areas = {stock: dict(site=stock, worker_ids=[1, 2], on_site_worker_ids=[1], current_resource_ids=[3],
                            current_resource_remaining={stock: 100}, nearest_dropoff={"straight_tiles": 3},
                            dropoff_building=building, dropoff_wood_cost=50, can_afford_dropoff=True)
                 for stock, building in buildings.items()}
        costs = dict(food=800, gold=200)
        short = dropoff_comparisons(report, areas, set(), resources={"gold": {"stock": 120}}, research_costs=costs)
        covered = dropoff_comparisons(report, areas, set(), resources={"gold": {"stock": 240}}, research_costs=costs)
        self.assertEqual(short["gold"]["research_budget"], dict(stock=120, cost=200, shortfall=80, covered=False))
        self.assertEqual(covered["gold"]["research_budget"], dict(stock=240, cost=200, shortfall=0, covered=True))
        self.assertEqual(covered["food"]["research_budget"], dict(stock=None, cost=800, shortfall=None, covered=None))
        self.assertNotIn("research_budget", covered["wood"])
        self.assertNotIn("research_budget", covered["stone"])
        for stock, building in buildings.items():
            work = covered[stock]["current_delivery"][0]
            self.assertEqual(short[stock]["current_delivery"], [work])
            self.assertEqual(work["new_dropoff"], dict(building=building, wood_cost=50, can_afford_wood=True))
            self.assertEqual((work["workers_on_site"], work["assigned_workers"]), (1, 2))

    def test_remote_active_mines_get_their_own_income_cards_before_any_build(self):
        report = {stock: {"sites": []} for stock in ("gold", "stone", "food")}
        close = dict(worker_ids=[1], current_resource_ids=[11], nearest_dropoff={"straight_tiles": 2})
        distant = dict(worker_ids=[2, 3], current_resource_ids=[12, 13],
                       nearest_dropoff={"straight_tiles": 8}, confirmed_delivery={"straight_tiles": 12})
        focus = dropoff_focus(report, {"gold": dict(close, other_area=distant), "stone": distant, "food": close})
        self.assertEqual(focus, {"gold", "stone"})
        self.assertEqual(select_economy_cards(dropoff_resources=focus),
                         ("economy-allocation", "gold-income", "stone-income", "resource-dropoff"))

    def test_knowledge_choice_uses_parsed_resource_and_keeps_explicit_requests_on_errors(self):
        worker = entity(21)
        berry = entity(46, "berries", food=125)
        targets = {21: worker, 46: berry}
        answer = dict(action="gather", actors=[21], target="B46")
        parsed = parse_decision(answer, targets, map_actions=True, feudal=True)
        self.assertEqual(select_economy_cards(knowledge_choice(answer, parsed)),
                         ("economy-allocation", "food-income"))
        self.assertEqual(select_economy_cards(knowledge_choice(dict(answer, knowledge_card="wood-income"))),
                         ("economy-allocation", "wood-income"))

    def test_stock_increase_reports_observed_delivery_and_ignores_future_samples(self):
        center = entity(10, "town_center", position=(5, 5, 0))
        worker = entity(21, food=10, position=(6, 5, 0))
        before = full(10, center, worker)
        after = full(11, center, dict(worker, food=0), food=35)
        future = full(13, center, dict(worker, food=0), food=100)
        proof = food_context(after, [before, future], [], set())["recent_stock"]
        self.assertEqual(proof["observed_delivery_game_s"], 11)
        self.assertEqual(proof["now"], 35)
        self.assertEqual(proof["increases"], 1)

    def test_recently_rejected_farm_is_consistent_in_all_model_views(self):
        farm = dict(entity(45, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        berry = entity(46, "berries", food=125)
        snapshot = full(30, entity(21), farm, berry)
        descriptions = [dict(id=45, tag="P45", kind="farm", work_state="open", on_screen=True),
                        dict(id=46, tag="B46", kind="berries"),
                        dict(id=47, tag="P47", kind="farm", work_state="open", on_screen=False)]
        ledger = resource_ledger(snapshot, [], [])
        workforce = workforce_context(snapshot, [])
        food = food_context(snapshot, [], [], {46})
        allocation = resource_allocation(workforce, ledger, descriptions, rejected_targets={45})
        summary = food_status(food, allocation)
        self.assertEqual(summary["current_targets"], ["P45", "B46"])
        self.assertEqual(summary["recently_rejected_targets"], ["P45"])
        model_objects = dispatch_descriptions(descriptions, allocation)
        self.assertEqual(model_objects[0]["work_state"], "open")
        self.assertEqual(model_objects[0]["dispatch_status"], "recently_rejected")
        self.assertEqual(model_objects[1], descriptions[1])
        prompt = feudal_prompt(snapshot, [], {}, model_objects, None, allocation=allocation)
        self.assertIn('"work_state": "open"', prompt)
        self.assertIn('"dispatch_status": "recently_rejected"', prompt)
        encoded_objects = json.loads(prompt.split("\n当前对象：", 1)[1])
        decoded = [dict(zip(OBJECT_COLUMNS, row[:-1], strict=True), **row[-1])
                   if isinstance(row, list) else row for row in encoded_objects]
        self.assertEqual(decoded, model_objects)
        refreshed = resource_allocation(workforce, ledger, descriptions)
        self.assertEqual(dispatch_descriptions(descriptions, refreshed)[0]["work_state"], "open")
        self.assertEqual(food_status(food, refreshed)["current_targets"], ["P45", "B46"])
        farm_targets = [tag for tag in summary["current_targets"] if tag.startswith("P")]
        order = parse_decision(dict(action="assign_farm", actor=21, target="P45"), snapshot.entities,
                               map_actions=True, feudal=True, farm_targets=farm_targets)
        self.assertEqual(command_from(order, snapshot, snapshot), 1)
