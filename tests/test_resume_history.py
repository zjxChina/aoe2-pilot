from dataclasses import asdict, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from aoe2_pilot.adapters.aoe2.xs.bridge.installer import OPENING_SCENES
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import command_path, command_verb, encode_command
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import PENDING_ITEMS_SCHEMA
from aoe2_pilot.adapters.aoe2.xs.trials.records import append, resume_history, trial_records
from xs_fixtures import entity, sample


class ResumeHistoryTests(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        output = directory / "run"
        output.mkdir()
        self.args = SimpleNamespace(output=output, profile=directory, map="arena", feudal=True)
        self.scene, self.token = OPENING_SCENES["arena"], 42
        self.mailbox = command_path(directory, self.scene)
        self.actions = output / "actions.jsonl"
        self.telemetry = output / "telemetry.jsonl"
        self.result = output / "result.json"
        self.result.write_text(json.dumps(dict(trial="feudal", scene=self.scene, token=self.token)), encoding="utf-8")
        self.train = dict(action="train", target=90, actors=[], action_id="1.1")
        self.before = sample(10, entity(90, "town_center"), entity(20, "wood", wood=100),
                             *(entity(ident) for ident in range(1, 8)))
        self.record_command(self.train, sequence=1, game_s=10, code=2)

    def submission(self, decision, sequence, turn):
        verb = command_verb(decision["action"], reassign=decision.get("reassign", False))
        self.mailbox.write_bytes(encode_command(self.token, sequence, verb, decision))
        return dict(submitted=True, sequence=sequence, verb=verb, turn=turn, command=decision)

    def record_command(self, decision, *, sequence, game_s, code):
        submission = self.submission(decision, sequence, sequence)
        receipt = dict(sequence=sequence, verb=submission["verb"], target=decision["target"], code=code, game_s=game_s)
        append(self.actions, submission)
        append(self.actions, dict(turn=sequence, receipt=receipt, command=dict(decision, **receipt)))
        append(self.telemetry, asdict(replace(self.before, game_s=game_s, receipt=receipt)))

    def test_late_partial_receipt_updates_its_item_and_is_recorded_once(self):
        order = dict(action="gather", target=20, actors=list(range(1, 7)), remaining_actors=[7],
                     reassign=True, resource="wood", action_id="2.1")
        request = dict(order, target="W20", actors=list(range(1, 8)))
        append(self.actions, dict(turn=2, action_id="2.1", game_s=10, frame="frame-2", answer=request, decision=order))
        item = dict(status="active", purpose="安排伐木", next_step="查看派工",
                    last_action=dict(action_id="2.1", status="unknown"))
        append(self.actions, dict(turn=2, event="pending_items", schema_version=PENDING_ITEMS_SCHEMA, items={"P2-1": item}))
        submission = self.submission(order, 2, 2)
        submission.pop("verb")  # Older journals only stored the resolved command and sequence.
        append(self.actions, submission)
        append(self.actions, dict(turn=2, event="action_feedback", game_s=11, action_id="2.1", action="gather",
                                  sequence=2, delivery="sent", receipt_status="unknown"))
        receipt = dict(sequence=2, verb=5, target=20, code=1, game_s=12)
        append(self.telemetry, asdict(replace(self.before, game_s=12, receipt=receipt)))
        original_mailbox = self.mailbox.read_bytes()

        resumed = resume_history(self.args)
        self.assertEqual((resumed[1], resumed[3]), (receipt, 3))
        commands, feedback, pending_items = resumed[4], resumed[11], resumed[13]
        linked = pending_items["P2-1"]["last_action"]
        self.assertEqual((linked["action_id"], linked["status"], linked["reason_code"]), ("2.1", "partial", "gather_partial"))
        self.assertEqual(commands[-1]["dispatch"]["unsent_actors"], [7])
        self.assertEqual(commands[-1]["dispatch"]["sent_actors"], list(range(1, 7)))
        self.assertEqual(feedback[-1]["requested_target"], "W20")
        self.assertEqual(feedback[-1]["receipt_status"], "accepted")
        self.assertEqual(feedback[-1]["awaiting_evidence"], "awaiting_gather_observation")
        journal = self.actions.read_bytes()
        self.assertEqual(resume_history(self.args)[4], commands)
        self.assertEqual(self.actions.read_bytes(), journal)
        self.assertEqual(self.mailbox.read_bytes(), original_mailbox)
        _, events, _ = trial_records(self.args.output)
        self.assertEqual([row["receipt"] for row in events if row.get("recovered")], [receipt])

    def test_late_build_receipt_consumes_only_its_review_and_only_if_accepted(self):
        first = dict(building="mill", point=[20, 20], observed_game_s=10)
        neighbor = dict(first, point=[23, 20])
        for review in (first, neighbor):
            append(self.actions, dict(event="build_site_review", turn=1, review=review))
        order = dict(action="build", building="mill", target=68, actors=[1], point=[19.5, 20],
                     site_review_reference=first, action_id="2.1")
        submission = self.submission(order, 2, 2)
        append(self.actions, submission)
        for sequence, code, expected_reviews, expected_status in (
            (2, 3, {("mill", (20, 20)), ("mill", (23, 20))}, "rejected"),
            (3, 4, {("mill", (23, 20))}, "accepted"),
        ):
            with self.subTest(code=code):
                if sequence == 3:
                    submission = self.submission(dict(order, action_id="3.1"), 3, 3)
                    append(self.actions, submission)
                receipt = dict(sequence=sequence, verb=3, target=68, code=code, game_s=10 + sequence)
                append(self.telemetry, asdict(replace(self.before, game_s=receipt["game_s"], receipt=receipt)))
                recovered = resume_history(self.args)
                self.assertEqual(recovered[1], receipt)
                self.assertEqual(set(recovered[8]), expected_reviews)
                self.assertEqual(recovered[11][-1]["receipt_status"], expected_status)
                self.assertEqual(recovered[-2]["mill"]["entry"]["receipt_status"], expected_status)
                self.assertEqual([command["sequence"] for command in recovered[4]], [1] if code == 3 else [1, 3])

    def test_unproven_late_receipts_leave_journal_and_mailbox_untouched(self):
        order = dict(action="gather", actors=[1], target=20, resource="wood", action_id="2.1")
        receipt = dict(sequence=2, verb=1, target=20, code=1, game_s=12)
        initial_actions, initial_telemetry = self.actions.read_bytes(), self.telemetry.read_bytes()
        for problem in ("no_submission", "duplicate", "duplicate_action", "wrong_payload", "wrong_verb", "wrong_target",
                        "no_receipt", "other_token"):
            with self.subTest(problem=problem):
                self.actions.write_bytes(initial_actions)
                self.telemetry.write_bytes(initial_telemetry)
                recorded = dict(order, actors=[2]) if problem == "wrong_payload" else order
                entry = dict(self.submission(order, 2, 2), command=recorded)
                if problem != "no_submission":
                    append(self.actions, entry)
                if problem == "duplicate":
                    append(self.actions, entry)
                if problem == "duplicate_action":
                    append(self.actions, dict(entry, sequence=3))
                actual_receipt = (dict(receipt, verb=5) if problem == "wrong_verb"
                                  else dict(receipt, target=21) if problem == "wrong_target" else receipt)
                if problem != "no_receipt":
                    append(self.telemetry, asdict(replace(self.before, game_s=12, receipt=actual_receipt)))
                token = self.token + 1 if problem == "other_token" else self.token
                self.result.write_text(json.dumps(dict(trial="feudal", scene=self.scene, token=token)), encoding="utf-8")
                journal, mailbox = self.actions.read_bytes(), self.mailbox.read_bytes()
                with self.assertRaisesRegex(ValueError, "Cannot resume"):
                    resume_history(self.args)
                self.assertEqual(self.actions.read_bytes(), journal)
                self.assertEqual(self.mailbox.read_bytes(), mailbox)

    def test_unknown_cancel_outlives_six_feedback_rows_until_a_new_train_is_accepted(self):
        append(self.actions, dict(event="cancel_villager", turn=2, game_s=12, result_game_s=13,
                                  result=dict(status="sent_unconfirmed", delivery="unknown")))
        for turn in range(3, 9):
            append(self.actions, dict(event="action_feedback", turn=turn, game_s=13 + turn, action="gather",
                                      delivery="not_sent", receipt_status="not_applicable"))
        first = resume_history(self.args)
        self.assertEqual(first[-1], 13)
        self.assertEqual([row["action"] for row in first[11]], ["gather"] * 6)
        self.record_command(dict(self.train, action_id="9.1"), sequence=2, game_s=23, code=5)
        self.assertEqual(resume_history(self.args)[-1], 13)
        self.record_command(dict(self.train, action_id="10.1"), sequence=3, game_s=24, code=2)
        self.assertIsNone(resume_history(self.args)[-1])
