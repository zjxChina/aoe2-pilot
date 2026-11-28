"""Request a game decision using the OpenAI Chat Completions format."""

from base64 import b64encode
from http.client import HTTPException
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from aoe2_pilot.core.model import ModelError


DECISION_PROMPT = (
    '你是游戏 Agent。根据当前画面和可用动作，作出一个决定并返回一个 JSON 对象。'
    '顶层必须有字符串字段 "action"，值是你选定的动作名。'
    '按本轮动作协议提供参数和理由。若协议允许 batch，子动作放在 actions 中。'
)


def completion_endpoint(base_url):
    url = urlsplit(base_url.strip().rstrip("/"))
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment):
        raise ValueError("--api-base-url must be an HTTP(S) API URL without credentials, query or fragment")
    if url.path.endswith("/chat/completions"):
        return url.geturl()
    return f"{url.geturl()}/chat/completions"


class OpenAICompatibleModel:
    def __init__(self, base_url, model, *, key_env="AOE2_PILOT_API_KEY", reasoning_effort=None, image_detail=None):
        self.endpoint = completion_endpoint(base_url)
        self.model = model
        self.key_env = key_env
        self.reasoning_effort = reasoning_effort
        self.image_detail = image_detail
        self._api_key = None

    def prepare(self):
        api_key = os.environ.get(self.key_env, "").strip()
        if not api_key and urlsplit(self.endpoint).hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ModelError("missing_credential", f"Set {self.key_env} before running")
        self._api_key = api_key

    def ask(self, *, images, prompt, timeout_seconds):
        if self._api_key is None:
            raise ModelError("not_prepared", "Call prepare() before requesting a decision")
        deadline = time.monotonic() + timeout_seconds
        content = [{"type": "text", "text": prompt}]
        for image in images:
            encoded = b64encode(image.data).decode("ascii")
            image_url = {"url": f"data:{image.mime_type};base64,{encoded}"}
            if self.image_detail is not None:
                image_url["detail"] = self.image_detail
            content.append({"type": "image_url", "image_url": image_url})
        payload = {
            "model": self.model,
            "max_tokens": 4096,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": DECISION_PROMPT},
                {"role": "user", "content": content},
            ],
        }
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        request = Request(self.endpoint, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, method="POST")
        if self._api_key:
            request.add_unredirected_header("Authorization", f"Bearer {self._api_key}")
        answer = self._read(request, deadline)
        try:
            choice = json.loads(answer)["choices"][0]
            if choice.get("finish_reason") == "length":
                raise ModelError("max_tokens", "The model cut off the decision")
            decision = json.loads(choice["message"]["content"])
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise ModelError("invalid_json", "The model returned no usable JSON object") from None
        if not isinstance(decision, dict):
            raise ModelError("invalid_json", "The model returned no usable JSON object")
        return decision

    @staticmethod
    def _read(request, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ModelError("model_timeout", "Model decision deadline expired")
        try:
            with urlopen(request, timeout=remaining) as response:
                body = bytearray()
                while True:
                    if time.monotonic() >= deadline:
                        raise ModelError("model_timeout", "Model decision deadline expired")
                    chunk = response.read1(65536)
                    if time.monotonic() >= deadline:
                        raise ModelError("model_timeout", "Model decision deadline expired")
                    if not chunk:
                        return body
                    body.extend(chunk)
        except HTTPError as error:
            error.close()
            code = "api_rejected" if 400 <= error.code < 500 else "api_unavailable"
            raise ModelError(code, f"Model API returned HTTP {error.code}") from None
        except URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise ModelError("model_timeout", "Model request timed out") from None
            raise ModelError("api_unavailable", "Could not connect to the model API") from None
        except TimeoutError:
            raise ModelError("model_timeout", "Model request timed out") from None
        except (OSError, HTTPException):
            raise ModelError("api_unavailable", "Model API connection ended unexpectedly") from None

    def close(self):
        self._api_key = None
