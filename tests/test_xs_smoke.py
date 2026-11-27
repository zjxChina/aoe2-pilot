"""Replay acceptance evidence for the legacy XS smoke trial."""

from dataclasses import replace
import unittest

from aoe2_pilot.adapters.aoe2.xs.trials.smoke_trial import evaluate
from xs_fixtures import entity, sample


class XSSmokeTests(unittest.TestCase):
    def test_verified_only_with_deposits_and_a_protected_worker(self):
        control = entity(13, master=120, food=4, action=613, target=71)
        center = entity(61, "town_center", position=(5, 5, 0))
        originals = {11, 12, 13}
        trace = []
        for second in range(1, 36):
            workers = [control, center]
            if second >= 5:
                workers.extend([entity(11, wood=10 if second < 20 else 0, target=51, action=613),
                                entity(12, wood=1, target=51, action=613)])
            if second >= 29:
                workers.append(entity(14, wood=8 if 31 <= second < 34 else 0,
                                      target=51 if second >= 31 else -1, action=613 if second >= 31 else -1))
            receipt = {"sequence": 2, "code": 2, "food_before": 50} if second == 6 else None
            trace.append(sample(second, *workers, wood=150 + (10 if second >= 20 else 0)
                                + (8 if second >= 34 else 0), food=0 if receipt else 50, receipt=receipt))
        orders = [
            dict(action="gather", actors=[11, 12], resource="wood", target=51, sequence=1, game_s=5),
            dict(action="train", actors=[], target=61, sequence=2, game_s=6),
            dict(action="gather", actors=[14], resource="wood", target=51, sequence=3, game_s=31),
        ]
        result = evaluate(trace, orders, originals)
        self.assertTrue(result["verified"])
        self.assertEqual(result["trained"]["ids"], [14])
        self.assertEqual(result["preserved"]["id"], 13)
        self.assertEqual(result["deposits"][-1]["actors"][0]["id"], 14)
        self.assertFalse(evaluate(trace[:-2], orders, originals)["verified"])
        only_original_deposits = [replace(row, entities={ident: unit if ident != 14 or row.game_s < 34
                                   else {**unit, "wood": 8} for ident, unit in row.entities.items()})
                                   for row in trace]
        self.assertFalse(evaluate(only_original_deposits, orders, originals)["verified"])
        altered = [replace(row, entities={ident: unit for ident, unit in row.entities.items() if ident != 13})
                   if row.game_s == 31 else row for row in trace]
        self.assertFalse(evaluate(altered, orders, originals)["verified"])


if __name__ == "__main__":
    unittest.main()
