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

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)
