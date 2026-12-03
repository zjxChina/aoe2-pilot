"""Estimate standard API charges from the provider's returned token counters."""

from datetime import timedelta, timezone
from decimal import Decimal


PRICING_AS_OF = "2026-12-02"
BEIJING_TIME = timezone(timedelta(hours=8))
FLASH_MODELS = {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"}
FLASH_RATES = (Decimal("0.02"), Decimal("1"), Decimal("4"))
LUNA_RATES = (Decimal("0.01"), Decimal("0.10"), Decimal("0.50"))
CHARGED_TOKENS = ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "completion_tokens")


def estimate_cost(host, model, usage, requested_at):
    """Return the estimate and applicable published rate assumptions."""
    if any(key not in usage for key in CHARGED_TOKENS):
        return None
    if host == "api.deepseek.com" and model in FLASH_MODELS:
        local = requested_at.astimezone(BEIJING_TIME)
        weekday_peak = local.weekday() < 5 and (9 <= local.hour < 12 or 14 <= local.hour < 18)
        # The weekday estimate assumes a non-holiday. The platform statement applies holiday prices.
        rate = "weekday_peak" if weekday_peak else "off_peak"
        currency, rates, multiplier = "CNY", FLASH_RATES, 2 if weekday_peak else 1
    elif host == "api.openai.com" and model == "gpt-6-luna" and usage.get("prompt_tokens", 0) <= 272_000:
        rate, currency, rates, multiplier = "standard", "USD", LUNA_RATES, 1
    else:
        return None
    amount = sum(usage[key] * price for key, price in zip(CHARGED_TOKENS, rates)) * multiplier / 1_000_000
    return dict(amount=format(amount, "f"), currency=currency, rate=rate, pricing_as_of=PRICING_AS_OF)
