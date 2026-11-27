"""Configuration for the official DeepSeek vision API."""

from .openai_compatible import OpenAICompatibleModel


class DeepSeekModel(OpenAICompatibleModel):
    def __init__(self, *, effort="off"):
        super().__init__("https://api.deepseek.com", "deepseek-flash", key_env="DEEPSEEK_API_KEY",
                         reasoning_effort={"off": "none", "low": "low"}[effort], image_detail="original")
