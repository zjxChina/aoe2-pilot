import io
import json
import os
from contextlib import redirect_stderr
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from aoe2_pilot.adapters.aoe2.xs.runtime.cli import main
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import prepare
from aoe2_pilot.adapters.aoe2.xs.runtime.runner import run
from aoe2_pilot.adapters.aoe2.xs.runtime.model_requests import ModelRequestBudget
from aoe2_pilot.adapters.aoe2.xs.trials.records import append, model_usage_summary
from aoe2_pilot.core.model import ModelError, ModelImage
from aoe2_pilot.providers import create_model
from aoe2_pilot.providers.deepseek import DeepSeekModel
from aoe2_pilot.providers.pricing import estimate_cost


_OPEN = "aoe2_pilot.providers.openai_compatible.urlopen"


def completion(content, finish_reason="stop", *, usage=None):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": content},
                                               "finish_reason": finish_reason}], "usage": usage}).encode("utf-8"))


class DeepSeekTests(unittest.TestCase):
    def setUp(self):
        self.model = DeepSeekModel()
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": " test-key "}):
            self.model.prepare()
        self.addCleanup(self.model.close)

    def test_posts_both_images_and_decodes_the_decision(self):
        images = ModelImage("raw.png", "image/png", b"raw"), ModelImage("ids.png", "image/png", b"ids")
        with patch(_OPEN, return_value=completion('{"action":"observe"}')) as send:
            decision = self.model.ask(images=images, prompt="选择下一步", timeout_seconds=5)

        self.assertEqual(decision, {"action": "observe"})
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertGreater(send.call_args.kwargs["timeout"], 0)
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertEqual(payload["max_tokens"], 4096)
        self.assertNotIn("max_completion_tokens", payload)
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertIn('顶层必须有字符串字段 "action"', payload["messages"][0]["content"])
        self.assertEqual(payload["messages"][1]["content"], [
            {"type": "text", "text": "选择下一步"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,cmF3", "detail": "original"}},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,aWRz", "detail": "original"}},
        ])

    def test_rejects_empty_invalid_and_truncated_decisions(self):
        for content, reason, code in (("   ", "stop", "invalid_json"), ("[]", "stop", "invalid_json"),
                                      ('{"action":"observe"}', "length", "max_tokens")):
            with self.subTest(code=code, content=content), patch(_OPEN, return_value=completion(content, reason)):
                with self.assertRaisesRegex(ModelError, code):
                    self.model.ask(images=(), prompt="choose", timeout_seconds=5)

    def test_maps_transport_failures_without_logging_the_error_body(self):
        for error, code in (
            (HTTPError("https://api.deepseek.com", 401, "bad credentials", {}, io.BytesIO(b"test-key")), "api_rejected"),
            (HTTPError("https://api.deepseek.com", 503, "unavailable", {}, io.BytesIO()), "api_unavailable"),
            (URLError(TimeoutError("timed out")), "model_timeout"),
        ):
            with self.subTest(code=code), patch(_OPEN, side_effect=error):
                with self.assertRaisesRegex(ModelError, code) as result:
                    self.model.ask(images=(), prompt="choose", timeout_seconds=5)
                self.assertNotIn("test-key", str(result.exception))

    def test_does_not_send_a_request_after_the_deadline(self):
        with patch(_OPEN) as send, self.assertRaisesRegex(ModelError, "model_timeout"):
            self.model.ask(images=(), prompt="choose", timeout_seconds=0)
        send.assert_not_called()

    def test_reports_usage_even_when_the_decision_cannot_be_parsed(self):
        reported = []
        usage = dict(prompt_tokens=100, prompt_cache_hit_tokens=70, prompt_cache_miss_tokens=30,
                     completion_tokens=10, unsupported_field="do not store")
        images = (ModelImage("raw.png", "image/png", b"raw"),)
        with patch(_OPEN, side_effect=[completion('{"action":"observe"}', usage=usage),
                                      completion('[]', usage=usage)]) as send:
            self.model.ask(images=images, prompt="first observation", timeout_seconds=5,
                           system_prompt="fixed rules", record_usage=reported.append)
            with self.assertRaisesRegex(ModelError, "invalid_json"):
                self.model.ask(images=images, prompt="changed observation", timeout_seconds=5,
                               system_prompt="fixed rules", record_usage=reported.append)
        messages = [json.loads(call.args[0].data)["messages"] for call in send.call_args_list]
        self.assertEqual(messages[0][0], messages[1][0])
        self.assertIn("fixed rules", messages[0][0]["content"])
        self.assertNotEqual(messages[0][1], messages[1][1])
        self.assertEqual(reported[0]["system_sha256"], reported[1]["system_sha256"])
        self.assertEqual(reported[0]["image_count"], 1)
        self.assertIsNotNone(datetime.fromisoformat(reported[0]["requested_at"]).utcoffset())
        self.assertEqual(reported[0]["estimated_cost"]["currency"], "CNY")
        self.assertEqual(reported[1]["error_code"], "invalid_json")
        self.assertEqual(reported[1]["error_stage"], "decision_type")
        self.assertEqual(reported[1]["usage"], {k: v for k, v in usage.items() if type(v) is int})

    def test_format_recovery_logs_the_stage_and_redacts_the_reply(self):
        report = []
        invalid = '{"action":"test-key", "private": <invalid>}'
        budget = ModelRequestBudget(self.model, 3)
        with patch(_OPEN, side_effect=[completion(invalid), completion('{"action":"observe"}'),
                                       completion('[]')]) as send:
            decision = budget.ask(images=(), prompt="choose", timeout_seconds=5, record_usage=report.append)
            with self.assertRaises(ModelError):
                budget.ask(images=(), prompt="choose again", timeout_seconds=5, record_usage=report.append)
        self.assertEqual(decision, {"action": "observe"})
        self.assertEqual(budget.attempted, 3)
        self.assertEqual([row["event"] for row in report],
                         ["model_usage", "model_format_retry", "model_usage", "model_usage"])
        self.assertEqual(report[0]["error_stage"], "decision_json")
        self.assertEqual(report[0]["finish_reason"], "stop")
        self.assertEqual(report[0]["json_error"]["position"], invalid.index("<"))
        self.assertNotIn("test-key", json.dumps(report))
        retry = json.loads(send.call_args_list[1].args[0].data)["messages"][1]["content"][0]["text"]
        self.assertIn("请重新提交一个完整 JSON 对象", retry)

        budget = ModelRequestBudget(self.model, 2)
        with patch(_OPEN, return_value=io.BytesIO(b'{"choices":[]}')) as send:
            with self.assertRaises(ModelError) as envelope:
                budget.ask(images=(), prompt="choose", timeout_seconds=5)
        self.assertEqual(envelope.exception.stage, "selection")
        send.assert_called_once()

    def test_format_recovery_includes_invalid_top_level_actions(self):
        valid = '{"action":"observe"}'
        invalid = ('{"actions":[{"action":"gather"}]}', '{"action":null,"actions":[{"action":"gather"}]}',
                   '{"action":"   "}', '{"action":1}', '{"action":["observe"]}')
        for reply in invalid:
            with self.subTest(reply=reply):
                events = []
                budget = ModelRequestBudget(self.model, 2)
                with patch(_OPEN, side_effect=[completion(reply), completion(valid)]) as send:
                    result = budget.ask(images=(), prompt="choose", timeout_seconds=5, record_usage=events.append)
                self.assertEqual(result, {"action": "observe"})
                self.assertEqual(send.call_count, 2)
                self.assertEqual(events[0]["error_stage"], "decision_action")
                self.assertEqual(events[1]["event"], "model_format_retry")
                self.assertEqual(events[1]["error_stage"], "decision_action")
                self.assertTrue(budget.exhausted)

        for limit, seconds in ((1, 5), (2, 1)):
            budget = ModelRequestBudget(self.model, limit)
            with patch(_OPEN, return_value=completion('{"action":null}')) as send:
                with self.assertRaisesRegex(ModelError, "invalid_action"):
                    budget.ask(images=(), prompt="choose", timeout_seconds=seconds)
            send.assert_called_once()

    def test_cost_estimate_follows_beijing_hours_and_currency(self):
        usage = dict(prompt_cache_hit_tokens=10000, prompt_cache_miss_tokens=20000, completion_tokens=1000)
        peak = datetime(2026, 12, 2, 1, tzinfo=timezone.utc)
        off_peak = datetime(2026, 12, 2, 4, tzinfo=timezone.utc)
        for host, model, when, currency, expected in (
            ("api.deepseek.com", "deepseek-flash", peak, "CNY", "0.0484"),
            ("api.deepseek.com", "deepseek-flash", off_peak, "CNY", "0.0242"),
            ("api.openai.com", "gpt-6-luna", peak, "USD", "0.0026"),
        ):
            with self.subTest(model=model, when=when):
                cost = estimate_cost(host, model, usage, when)
                self.assertEqual((cost["currency"], Decimal(cost["amount"])), (currency, Decimal(expected)))
        self.assertIsNone(estimate_cost("api.deepseek.com", "deepseek-flash", {}, peak))
        self.assertIsNone(estimate_cost("model.example", "deepseek-flash", usage, peak))

    def test_run_usage_aggregates_only_known_cache_pairs(self):
        with TemporaryDirectory() as folder:
            journal = Path(folder) / "actions.jsonl"
            append(journal, dict(event="model_usage", usage=dict(prompt_cache_hit_tokens=50, prompt_cache_miss_tokens=50),
                                 estimated_cost=dict(currency="CNY", amount="0.002")))
            append(journal, dict(event="model_usage", usage=dict(prompt_cache_hit_tokens=100, prompt_cache_miss_tokens=0),
                                 estimated_cost=dict(currency="USD", amount="0.00001")))
            append(journal, dict(event="model_usage", usage=dict(prompt_tokens=900, completion_tokens=2)))
            append(journal, dict(event="model_usage", usage={}, error_code="api_rejected"))
            summary = model_usage_summary(journal)
        self.assertEqual(summary["requests"], 4)
        self.assertEqual(summary["responses_with_usage"], 3)
        self.assertEqual(summary["responses_with_cache_counts"], 2)
        self.assertEqual(summary["input_cache_hit_rate"], 0.75)
        self.assertEqual(summary["estimated_costs"], {"CNY": "0.002", "USD": "0.00001"})
        self.assertEqual(summary["requests_without_cost_estimate"], 2)

    def test_run_reports_a_missing_key_before_waiting_for_the_game(self):
        with TemporaryDirectory() as folder:
            profile = Path(folder)
            prepare(profile)
            output = profile / "run"
            args = SimpleNamespace(confirm_offline_single_player=True, resume=False, profile=profile,
                                   output=output, effort="off")
            with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}), patch(
                "aoe2_pilot.adapters.aoe2.xs.runtime.runner.Collector"
            ) as collector, patch("builtins.print"):
                self.assertEqual(run(args), 1)
            collector.assert_not_called()
            status = json.loads((output / "result.json").read_text(encoding="utf-8"))["status"]
            self.assertIn("missing_credential", status)


class OpenAICompatibleTests(unittest.TestCase):
    def test_official_openai_uses_completion_token_limit(self):
        model = create_model(provider="openai-compatible", api_base_url="https://api.openai.com/v1",
                             model="gpt-6-luna")
        with patch.dict(os.environ, {"AOE2_PILOT_API_KEY": "openai-test-key"}):
            model.prepare()
        with patch(_OPEN, return_value=completion('{"action":"observe"}')) as send:
            model.ask(images=(), prompt="observe", timeout_seconds=5)
        payload = json.loads(send.call_args.args[0].data)
        self.assertEqual(payload["max_completion_tokens"], 4096)
        self.assertNotIn("max_tokens", payload)

    def test_normalizes_standard_cached_token_details(self):
        model = create_model(provider="openai-compatible", api_base_url="http://localhost:11434", model="local")
        with patch.dict(os.environ, {"AOE2_PILOT_API_KEY": ""}):
            model.prepare()
        reported = []
        usage = dict(prompt_tokens=30, completion_tokens=4, prompt_tokens_details={"cached_tokens": 12})
        with patch(_OPEN, return_value=completion('{"action":"observe"}', usage=usage)):
            model.ask(images=(), prompt="observe", timeout_seconds=5, record_usage=reported.append)
        self.assertEqual(reported[0]["usage"], dict(prompt_tokens=30, completion_tokens=4,
                                                   prompt_cache_hit_tokens=12, prompt_cache_miss_tokens=18))

    def test_custom_api_uses_its_own_key_and_standard_image_parts(self):
        model = create_model(provider="openai-compatible", api_base_url="https://model.example/v1/",
                             model="vision-test")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "deepseek-test-key", "AOE2_PILOT_API_KEY": "other-test-key"}):
            model.prepare()
        with patch(_OPEN, return_value=completion('{"action":"observe"}')) as send:
            decision = model.ask(images=(ModelImage("scene.png", "image/png", b"raw"),),
                                 prompt="choose", timeout_seconds=5)

        self.assertEqual(decision, {"action": "observe"})
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, "https://model.example/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer other-test-key")
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], "vision-test")
        self.assertEqual(payload["max_tokens"], 4096)
        self.assertNotIn("reasoning_effort", payload)
        self.assertEqual(payload["messages"][1]["content"][1], {
            "type": "image_url", "image_url": {"url": "data:image/png;base64,cmF3"},
        })

    def test_local_api_can_run_without_a_key(self):
        endpoint = "http://127.0.0.1:11434/v1/chat/completions"
        model = create_model(provider="openai-compatible", api_base_url=endpoint, model="local-vision")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "deepseek-test-key", "AOE2_PILOT_API_KEY": ""}):
            model.prepare()
        with patch(_OPEN, return_value=completion('{"action":"observe"}')) as send:
            model.ask(images=(), prompt="choose", timeout_seconds=5)
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, endpoint)
        self.assertIsNone(request.get_header("Authorization"))

    def test_remote_api_does_not_fall_back_to_the_deepseek_key(self):
        model = create_model(provider="openai-compatible", api_base_url="https://model.example/v1",
                             model="vision-test")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "deepseek-test-key", "AOE2_PILOT_API_KEY": ""}):
            with self.assertRaisesRegex(ModelError, "AOE2_PILOT_API_KEY"):
                model.prepare()

    def test_cli_explains_incomplete_provider_configuration_before_creating_output(self):
        with TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            error = io.StringIO()
            with redirect_stderr(error), self.assertRaises(SystemExit) as result:
                main(["--profile", folder, "run", "--confirm-offline-single-player", "--output", str(output),
                      "--feudal", "--provider", "openai-compatible", "--model", "vision-test"])
            self.assertEqual(result.exception.code, 2)
            self.assertIn("requires --api-base-url and --model", error.getvalue())
            self.assertFalse(output.exists())

    def test_cli_requires_an_explicit_task_and_applies_task_budgets(self):
        base = ["--profile", "profile", "run", "--confirm-offline-single-player", "--output", "run"]
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as result:
            main(base)
        self.assertEqual(result.exception.code, 2)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as result:
            main(base + ["--feudal", "--max-model-requests", "0"])
        self.assertEqual(result.exception.code, 2)

        fast_castle = ["--backend", "aoe2control", "--map", "fast-castle", "--task-mode"]
        for flags, expected in ((["--feudal"], (780, 150, 24, 120)),
                                (fast_castle, (1320, 220, 24, 120)),
                                (fast_castle + ["--seconds", "40", "--turns", "8"], (40, 8, 24, 120)),
                                (["--build-dropoffs"], (600, 100, 24, 120)),
                                (["--xs-smoke-test"], (360, 38, 18, 30)),
                                (["--feudal", "--resume", "--post-feudal-game-seconds", "90"], (600, 120, 24, 120)),
                                (["--feudal", "--seconds", "25", "--turns", "5"], (25, 5, 24, 120))):
            with self.subTest(flags=flags), patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.run", return_value=0) as invoked:
                self.assertEqual(main(base + flags), 0)
                args = invoked.call_args.args[0]
                self.assertEqual((args.seconds, args.turns, args.model_seconds, args.listen_wait), expected)
        with patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.run", return_value=0) as invoked:
            self.assertEqual(main(base + ["--feudal", "--max-model-requests", "30"]), 0)
        self.assertEqual(invoked.call_args.args[0].max_model_requests, 30)
