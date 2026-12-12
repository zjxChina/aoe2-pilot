"""Image payload and error used by the model adapter."""

from dataclasses import dataclass
import hashlib


@dataclass(frozen=True, slots=True)
class ModelImage:
    """One image handed to the model, with provenance for the report."""

    name: str
    mime_type: str
    data: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("model image name must be a non-empty string.")
        if not isinstance(self.mime_type, str) or not self.mime_type:
            raise ValueError("model image mime_type must be a non-empty string.")
        if not isinstance(self.data, bytes) or not self.data:
            raise ValueError("model image data must be non-empty bytes.")

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    def describe(self) -> dict:
        return {
            "name": self.name,
            "mime_type": self.mime_type,
            "bytes": len(self.data),
            "sha256": self.digest,
        }


class ModelError(RuntimeError):
    """A recognised model/transport failure with a stable code for the report."""

    def __init__(self, code: str, detail: str = "", *, stage: str | None = None) -> None:
        self.code = code
        self.detail = detail
        self.stage = stage
        super().__init__(f"{code}: {detail}" if detail else code)


def require_decision_action(answer):
    """Read the action field shared by model decisions and tool requests."""
    if not isinstance(answer, dict):
        raise ValueError("Expected one JSON object")
    if "action" not in answer:
        raise ValueError('missing_action: 决策 JSON 顶层缺少必填字段 "action"，请填写本轮选定的动作名和对应参数。')
    action = answer["action"]
    if not isinstance(action, str) or not action.strip():
        raise ValueError('invalid_action: "action" 必须是本轮可用动作的名称。')
    return action
