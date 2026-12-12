"""An invocation-wide limit on model request attempts."""

import time

from aoe2_pilot.core.model import ModelError


FORMAT_RETRY_STAGES = {"decision_content", "decision_json", "decision_type", "decision_action"}
MIN_FORMAT_RETRY_SECONDS = 2


class ModelRequestBudget:
    def __init__(self, model, limit):
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("Model request limit must be a positive integer")
        self.model = model
        self.limit = limit
        self.attempted = 0
        self.format_retry_used = False

    def start_turn(self):
        self.format_retry_used = False

    @property
    def exhausted(self):
        return self.limit is not None and self.attempted >= self.limit

    def ask(self, **kwargs):
        deadline = time.monotonic() + kwargs["timeout_seconds"]
        try:
            return self._attempt(**kwargs)
        except ModelError as error:
            remaining = deadline - time.monotonic()
            if (error.code != "invalid_json" or error.stage not in FORMAT_RETRY_STAGES or self.format_retry_used
                    or self.exhausted or remaining < MIN_FORMAT_RETRY_SECONDS):
                raise
            self.format_retry_used = True
            if record := kwargs.get("record_usage"):
                record(dict(event="model_format_retry", error_stage=error.stage, remaining_s=round(remaining, 3)))
            correction = ('\n请重新提交一个完整 JSON 对象。顶层 "action" 必须是本轮可用动作名的非空字符串。'
                          '如选择 batch，同一对象的 actions 中填写各子动作。')
            return self._attempt(**dict(kwargs, prompt=kwargs["prompt"] + correction, timeout_seconds=remaining))

    def _attempt(self, **kwargs):
        if self.exhausted:
            raise ModelError("model_request_budget", "本次运行的模型请求次数已用完。")
        self.attempted += 1
        return self.model.ask(**kwargs)
