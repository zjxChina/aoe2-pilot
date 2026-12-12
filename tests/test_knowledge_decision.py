import unittest
from dataclasses import replace
from unittest.mock import Mock

from aoe2_pilot.adapters.aoe2.xs.observation.economy_knowledge import load_economy_knowledge, select_economy_cards
from aoe2_pilot.adapters.aoe2.xs.observation.task_observation import task_instructions
from aoe2_pilot.adapters.aoe2.xs.runtime.knowledge_decision import KnowledgeDecision
from aoe2_pilot.adapters.aoe2.xs.runtime.model_requests import ModelRequestBudget
from aoe2_pilot.adapters.aoe2.xs.trials.fast_castle import FAST_CASTLE
from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import feudal_prompt, opening_instructions
from aoe2_pilot.core.model import ModelError
from xs_fixtures import sample


class KnowledgeDecisionTests(unittest.TestCase):
    def setUp(self):
        self.knowledge = load_economy_knowledge()
        self.consultation = KnowledgeDecision(self.knowledge)
        self.lookup = dict(action="consult_knowledge", question="散木耗尽后如何接续？",
                           cards=["wood-income", "resource-dropoff"])
        self.events = []

    def ask(self, model, *, clock=lambda: 10, automatic_cards=("economy-allocation",), **context):
        return self.consultation.ask(model, images=(), prompt="本轮观察", cards=automatic_cards,
                                     deadline=20, record=self.events.append, clock=clock, **context)

    def test_consultation_precedes_action_and_plan_reuses_card_bodies(self):
        camera = dict(action="camera", site="S1")
        observe = dict(action="observe")
        model = Mock()
        model.ask.side_effect = [self.lookup, camera, observe]
        self.assertEqual(self.ask(model, automatic_cards=("wood-income",)), camera)
        first, second = [call.kwargs["prompt"] for call in model.ask.call_args_list]
        self.assertNotIn(self.knowledge["resource-dropoff"], first)
        self.assertIn(self.knowledge["resource-dropoff"], second)
        self.assertEqual(second.count(self.knowledge["wood-income"]), 1)
        self.assertEqual(self.events[0]["status"], "loaded")

        self.assertEqual(self.ask(model), observe)
        self.assertEqual(model.ask.call_count, 3)
        next_prompt = model.ask.call_args.kwargs["prompt"]
        self.assertIn(self.lookup["question"], next_prompt)
        self.assertIn(self.knowledge["resource-dropoff"], next_prompt)
        self.assertEqual(len(self.events), 1)

    def test_new_question_replaces_plan_and_null_closes_it(self):
        self.consultation.plan = dict(question="原木材计划", cards=["wood-income"])
        lookup = dict(action="consult_knowledge", question="粮食交付点怎样选？", cards=["food-income"])
        model = Mock()
        model.ask.side_effect = [lookup, dict(action="observe", knowledge_plan=None), dict(action="observe")]
        self.ask(model)
        self.assertIn(self.knowledge["food-income"], model.ask.call_args.kwargs["prompt"])
        self.assertNotIn(self.knowledge["wood-income"], model.ask.call_args.kwargs["prompt"])
        self.assertIsNone(self.consultation.plan)
        self.assertEqual(self.events[-1]["event"], "knowledge_plan_closed")
        self.ask(model)
        self.assertNotIn(self.knowledge["food-income"], model.ask.call_args.kwargs["prompt"])

    def test_food_transition_experience_is_available_on_demand(self):
        card = "food-transition-experience"
        base_cards = select_economy_cards(dict(action="gather", resource="berries"))
        lookup = dict(action="consult_knowledge", question="天然食物仍在入库，怎么接上农田？", cards=[card])
        model = Mock()
        model.ask.side_effect = [lookup, dict(action="observe"), dict(action="observe")]
        self.ask(model, automatic_cards=base_cards, food_facts=dict(wood=dict(stock=54)))
        self.ask(model, automatic_cards=base_cards, food_facts=dict(wood=dict(stock=64)))
        first, after_lookup, next_turn = [call.kwargs["prompt"] for call in model.ask.call_args_list]
        self.assertIn("food-income", base_cards)
        self.assertNotIn(card, base_cards)
        self.assertNotIn(self.knowledge[card], first)
        self.assertNotIn("当前采食与开田预算", first)
        self.assertEqual(after_lookup.count(self.knowledge[card]), 1)
        self.assertIn('"stock": 54', after_lookup)
        self.assertIn("可观察的回查条件", opening_instructions())
        self.assertIn('"pending_items"', opening_instructions())
        self.assertIn('action_step', opening_instructions())
        self.assertNotIn('"food_plan"', opening_instructions())
        self.assertNotIn('\"review_when\"', opening_instructions())
        self.assertEqual(next_turn.count(self.knowledge[card]), 1)
        self.assertIn('"stock": 64', next_turn)
        self.assertNotIn('"stock": 54', next_turn)
        self.assertEqual(self.events[0]["status"], "loaded")

    def test_fast_castle_experience_is_discoverable_without_preloading(self):
        card = "fast-castle-experience"
        consultation = KnowledgeDecision(self.knowledge, instructions=task_instructions(FAST_CASTLE))
        cards = select_economy_cards(dict(action="train"))
        model = Mock()
        model.ask.side_effect = [dict(action="consult_knowledge", question="如何准备升城堡的资源？", cards=[card]),
                                 dict(action="observe"), dict(action="observe")]
        for turn in (1, 2):
            consultation.ask(model, images=(), prompt=f"本轮观察 {turn}", cards=cards,
                             deadline=20, record=self.events.append, clock=lambda: 10)
        first, after_lookup, next_turn = [call.kwargs for call in model.ask.call_args_list]
        self.assertIn(card, first["system_prompt"])
        self.assertNotIn(card, cards)
        self.assertNotIn(self.knowledge[card], first["system_prompt"] + first["prompt"])
        self.assertEqual(after_lookup["prompt"].count(self.knowledge[card]), 1)
        self.assertEqual(next_turn["prompt"].count(self.knowledge[card]), 1)
        self.assertEqual(self.events[0]["status"], "loaded")

    def test_closing_the_card_keeps_the_supplied_observation(self):
        self.consultation.plan = dict(question="何时开始开田？", cards=["food-transition-experience"])
        model = Mock()
        model.ask.side_effect = [dict(action="observe", knowledge_plan=None), dict(action="observe")]
        self.ask(model, food_facts=dict(farm=dict(wood_shortfall=11)))
        self.assertIn('"wood_shortfall": 11', model.ask.call_args.kwargs["prompt"])
        self.assertIsNone(self.consultation.plan)
        prompt = '你提出的未完成事项：[{"id":"todo-1-1","review":{"status":"met","readings":[0,1]}}]'
        self.consultation.ask(model, images=(), prompt=prompt, cards=(), deadline=20, record=self.events.append,
                              clock=lambda: 10, food_facts=dict(farm=dict(wood_shortfall=0)))
        request = model.ask.call_args.kwargs["prompt"]
        self.assertEqual(request.count(prompt), 1)
        self.assertNotIn("当前采食与开田预算", request)

    def test_unknown_card_is_reported_and_second_lookup_cannot_execute(self):
        bad_lookup = dict(self.lookup, cards=["../wood-income"])
        model = Mock()
        model.ask.side_effect = [bad_lookup, self.lookup]
        with self.assertRaisesRegex(ValueError, "查阅次数已用完"):
            self.ask(model)
        self.assertEqual(model.ask.call_count, 2)
        self.assertEqual(self.events[0]["status"], "no_match")
        self.assertIn("未找到所选资料", model.ask.call_args.kwargs["prompt"])
        self.assertIsNone(self.consultation.plan)

    def test_site_lookup_returns_current_facts_before_game_action(self):
        query = dict(action="inspect_site", site="berries-21")
        gather = dict(action="gather", actors=[11], site="berries-21")
        model = Mock()
        model.ask.side_effect = [query, gather]
        report = dict(status="observed", observed_game_s=23, sites=[dict(site="berries-21", current_remaining=75)])
        inspect_site = Mock(return_value=report)
        self.assertEqual(self.ask(model, queries={"inspect_site": inspect_site}), gather)
        inspect_site.assert_called_once_with(query)
        first, second = [call.kwargs["prompt"] for call in model.ask.call_args_list]
        self.assertNotIn("current_remaining", first)
        self.assertIn('"current_remaining":75', second)
        self.assertEqual(self.events[0]["event"], "site_lookup")
        self.assertEqual(self.events[0]["result"], report)
        self.assertIsNone(self.consultation.plan)

    def test_lookup_and_timeout_count_against_the_request_limit(self):
        model = Mock()
        model.ask.side_effect = [ModelError("model_timeout"), self.lookup]
        budget = ModelRequestBudget(model, 2)
        with self.assertRaisesRegex(ModelError, "model_timeout"):
            self.ask(budget)
        with self.assertRaisesRegex(ModelError, "model_request_budget"):
            self.ask(budget)
        self.assertEqual(model.ask.call_count, 2)
        self.assertEqual(budget.attempted, 2)
        self.assertTrue(budget.exhausted)
        self.assertEqual(self.events[-1]["event"], "knowledge_lookup")

    def test_lookup_and_action_share_one_deadline(self):
        ticks = iter((10, 10, 21, 21))
        model = Mock()
        model.ask.return_value = self.lookup
        with self.assertRaises(ModelError) as error:
            self.ask(model, clock=lambda: next(ticks))
        self.assertEqual(error.exception.code, "model_timeout")
        self.assertEqual(model.ask.call_count, 1)
        self.assertEqual(self.consultation.plan["cards"], self.lookup["cards"])

    def test_castle_prefix_survives_age_change_and_knowledge_lookup(self):
        instructions = opening_instructions(castle_trial=True)
        self.consultation = KnowledgeDecision(self.knowledge, instructions=instructions,
                                              pinned_cards=("economy-allocation",))
        model = Mock()
        model.ask.side_effect = [dict(action="observe"), self.lookup, dict(action="observe")]
        for age in (0, 1):
            snapshot = replace(sample(10 + age), age=age)
            dynamic = feudal_prompt(snapshot, [], {}, [], None, castle_trial=True, include_instructions=False)
            self.consultation.ask(model, images=(), prompt=dynamic, cards=("economy-allocation",),
                                  deadline=20, record=self.events.append, clock=lambda: 10)
        calls = [call.kwargs for call in model.ask.call_args_list]
        system = calls[0]["system_prompt"]
        self.assertTrue(all(call["system_prompt"] == system for call in calls))
        self.assertIn('"action":"production","operation":"research","item":"feudal"', system)
        self.assertIn('"action":"production","operation":"research","item":"castle"', system)
        self.assertEqual(system.count(self.knowledge["economy-allocation"]), 1)
        self.assertTrue(all(self.knowledge["economy-allocation"] not in call["prompt"] for call in calls))
        self.assertNotIn(self.knowledge["wood-income"], calls[1]["prompt"])
        self.assertIn(self.knowledge["wood-income"], calls[2]["prompt"])
