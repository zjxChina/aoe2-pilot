"""Request a game decision using the OpenAI Chat Completions format."""

from base64 import b64encode
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPException
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from aoe2_pilot.core.model import ModelError, require_decision_action
from .pricing import estimate_cost


DECISION_PROMPT = (
    '你是游戏 Agent。根据当前画面和可用动作，作出一个决定并返回一个 JSON 对象。'
    '顶层必须有字符串字段 "action"，值是你选定的动作名。'
    '按本轮动作协议提供参数和理由。若协议允许 batch，子动作放在 actions 中。'
)
TOKEN_USAGE_FIELDS = ("prompt_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens",
                      "completion_tokens", "total_tokens")


def token_usage(response):
    """Extract the reported token counters across compatible response formats."""
    raw = response.get("usage")
    if not isinstance(raw, dict):
        return {}
    usage = {key: raw[key] for key in TOKEN_USAGE_FIELDS if type(raw.get(key)) is int and raw[key] >= 0}
    hit, miss = "prompt_cache_hit_tokens", "prompt_cache_miss_tokens"
    details = raw.get("prompt_tokens_details")
    if isinstance(details, dict) and hit not in usage:
        cached = details.get("cached_tokens")
        if type(cached) is int and cached >= 0:
            usage[hit] = cached
    if "prompt_tokens" in usage and hit in usage and miss not in usage and usage[hit] <= usage["prompt_tokens"]:
        usage[miss] = usage["prompt_tokens"] - usage[hit]
    return usage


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
        self.completion_limit_field = (
            "max_completion_tokens" if urlsplit(self.endpoint).hostname == "api.openai.com" else "max_tokens"
        )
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

    def ask(self, *, images, prompt, timeout_seconds, system_prompt="", record_usage=None):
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
        system = f"{DECISION_PROMPT}\n\n{system_prompt}" if system_prompt else DECISION_PROMPT
        payload = {
            "model": self.model,
            self.completion_limit_field: 4096,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
        }
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        request = Request(self.endpoint, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, method="POST")
        if self._api_key:
            request.add_unredirected_header("Authorization", f"Bearer {self._api_key}")
        error_code = None
        usage, diagnostics = {}, {}
        requested_at = datetime.now(timezone.utc)
        stage = "response_read"
        try:
            answer = self._read(request, deadline)
            diagnostics["response_bytes"] = len(answer)
            stage = "response_json"
            response = json.loads(answer)
            if isinstance(response, dict):
                usage = token_usage(response)
            stage = "selection"
            choice = response["choices"][0]
            finish = choice.get("finish_reason")
            if finish in ("stop", "length", "content_filter", "tool_calls", "function_call"):
                diagnostics["finish_reason"] = finish
            elif finish is not None:
                diagnostics["finish_reason"] = "other"
            if finish == "length":
                raise ModelError("max_tokens", "The model cut off the decision")
            stage = "decision_content"
            content_text = choice["message"]["content"]
            if not isinstance(content_text, str):
                raise ValueError("Decision must contain text")
            diagnostics["content_characters"] = len(content_text)
            if not content_text.strip():
                raise ValueError("Decision content is empty")
            stage = "decision_json"
            decision = json.loads(content_text)
            stage = "decision_type"
            if not isinstance(decision, dict):
                raise ValueError("Decision must be an object")
            stage = "decision_action"
            require_decision_action(decision)
            return decision
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            error_code = "invalid_json"
            diagnostics["error_stage"] = stage
            if isinstance(error, json.JSONDecodeError):
                diagnostics["json_error"] = dict(line=error.lineno, column=error.colno, position=error.pos)
                if stage == "decision_json":
                    excerpt = content_text[max(0, error.pos - 48):error.pos + 48]
                    diagnostics["json_structure"] = "".join(char if char in '{}[]:," \t\r\n' else "·" for char in excerpt)
            detail = str(error) if stage == "decision_action" else f"The model returned no usable JSON object ({stage})"
            raise ModelError("invalid_json", detail, stage=stage) from None
        except ModelError as error:
            error_code = error.code
            raise
        finally:
            if record_usage is not None:
                record_usage(dict(event="model_usage", model=self.model, requested_at=requested_at.isoformat(),
                                  image_count=len(content) - 1, system_sha256=sha256(system.encode("utf-8")).hexdigest(),
                                  system_characters=len(system), dynamic_characters=len(prompt),
                                  usage=usage, error_code=error_code,
                                  estimated_cost=estimate_cost(urlsplit(self.endpoint).hostname, self.model,
                                                               usage, requested_at), **diagnostics))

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
