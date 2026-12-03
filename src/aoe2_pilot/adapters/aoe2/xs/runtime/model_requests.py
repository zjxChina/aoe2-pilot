"""An invocation-wide limit on model request attempts."""

from aoe2_pilot.core.model import ModelError


class ModelRequestBudget:
    def __init__(self, model, limit):
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("Model request limit must be a positive integer")
        self.model = model
        self.limit = limit
        self.attempted = 0

    @property
    def exhausted(self):
        return self.limit is not None and self.attempted >= self.limit

    def ask(self, **kwargs):
        if self.exhausted:
            raise ModelError("model_request_budget", "本次运行的模型请求次数已用完。")
        self.attempted += 1
        return self.model.ask(**kwargs)
