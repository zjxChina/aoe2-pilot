from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_preflight import check_batch_conflicts
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import CONTINUE_BUILD, CONTINUE_BUILD_REASSIGN, PACKET, encode
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import observed_effect
from aoe2_pilot.adapters.aoe2.xs.observation.construction import foundation_observation
from aoe2_pilot.adapters.aoe2.xs.runtime.action_batch import decision_actions
from xs_fixtures import entity, sample


class ConstructionContinuationTests(TestCase):
    def setUp(self):
        self.house = dict(entity(4873, 'house', master=70), build_points=0, required_points=25)
        self.worker = entity(11)
        self.observed = sample(8, self.worker, self.house, wood=0)
        self.request = dict(action='continue_build', target='H4873', actors=[11])

    def test_existing_foundation_can_be_ordered_without_wood_or_placement(self):
        self.assertEqual(foundation_observation(self.observed)[0]['state'], 'no_builder_observed')
        actions, deferred = decision_actions(dict(action='batch', actions=[self.request]), allow_batch=True)
        self.assertEqual(actions, (self.request,))
        self.assertFalse(deferred)
        order = parse_decision(self.request, self.observed.entities, map_actions=True, feudal=True)
        self.assertEqual(order['building'], 'house')
        self.assertNotIn('point', order)
        verb = command_from(order, self.observed, replace(self.observed, game_s=9))
        self.assertEqual(verb, CONTINUE_BUILD)
        self.assertEqual(PACKET.unpack(encode(123, 1, verb, order['target'], order['actors']))[3:8],
                         (CONTINUE_BUILD, 4873, 1, 11, -1))
        with self.assertRaisesRegex(ActionCheckError, '已有地基'):
            parse_decision(dict(self.request, building='mill'), self.observed.entities, map_actions=True, feudal=True)
        with self.assertRaisesRegex(ActionCheckError, '本批'):
            check_batch_conflicts(order, [dict(action='gather', actors=[11])])

    def test_live_validation_rejects_completion_or_unapproved_reassignment(self):
        order = parse_decision(self.request, self.observed.entities, map_actions=True, feudal=True)
        for rows in ([self.worker], [self.worker, dict(self.house, build_points=25)]):
            with self.subTest(rows=rows), self.assertRaisesRegex(ActionCheckError, '已完工或不再可用'):
                command_from(order, self.observed, sample(9, *rows))
        gathering = dict(self.worker, target=15, action=609)
        current = sample(9, gathering, self.house)
        with self.assertRaisesRegex(ActionCheckError, 'reassign'):
            command_from(order, self.observed, current)
        self.assertEqual(command_from(dict(order, reassign=True), self.observed, current), CONTINUE_BUILD_REASSIGN)
        building_elsewhere = sample(9, dict(gathering, action=602), self.house)
        with self.assertRaisesRegex(ActionCheckError, '正在施工'):
            command_from(dict(order, reassign=True), self.observed, building_elsewhere)

    def test_receipt_requires_worker_target_or_completion_evidence(self):
        order = parse_decision(self.request, self.observed.entities, map_actions=True, feudal=True)
        self.assertEqual(observed_effect(SimpleNamespace(snapshot=self.observed), None, order)['state'],
                         'construction_unconfirmed')
        current = sample(9, dict(self.worker, action=602, target=4873), dict(self.house, build_points=2))
        foundation = foundation_observation(current)[0]
        self.assertEqual((foundation['state'], foundation['builder_ids'], foundation['build_points']), ('has_builders', [11], 2))
        self.assertEqual(observed_effect(SimpleNamespace(snapshot=current), None, order),
                         dict(state='construction_target_observed', structure_id=4873, workers_matching_target=[11]))
        completed = sample(34, self.worker, dict(self.house, build_points=25))
        self.assertFalse(foundation_observation(completed))
        self.assertEqual(observed_effect(SimpleNamespace(snapshot=completed), None, order)['state'], 'completed')
