"""Choose a model API for the game runner."""

from .deepseek import DeepSeekModel
from .openai_compatible import OpenAICompatibleModel


def create_model(*, provider="deepseek", api_base_url=None, model=None, effort="off"):
    if provider == "deepseek":
        if api_base_url is not None or model is not None:
            raise ValueError("--api-base-url and --model require --provider openai-compatible")
        return DeepSeekModel(effort=effort)
    if provider == "openai-compatible":
        if not (api_base_url and api_base_url.strip() and model and model.strip()):
            raise ValueError("--provider openai-compatible requires --api-base-url and --model")
        if effort != "off":
            raise ValueError("--effort low is available with --provider deepseek")
        return OpenAICompatibleModel(api_base_url, model.strip())
    raise ValueError(f"Unknown model provider: {provider}")
