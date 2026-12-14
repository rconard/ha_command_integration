"""Google usage only. Price the counts without estimating tokens from text or images."""

# https://aistudio.google.com/docs/pricing#gemini-4-hydrogen (standard USD)
INPUT_NUSD = 1500
OUTPUT_NUSD = 7500
CACHED_NUSD = 75
METHOD = "hydrogen-google-usage-v1"


def _count(n):
    return type(n) is int and 0 <= n <= 10_000_000


def modalities(details, inputs):
    """Keep only explicitly reported, internally consistent modality counts."""
    if not isinstance(details, list) or not details:
        return {}
    counts = {}
    for detail in details:
        if not isinstance(detail, dict) or not _count(detail.get("tokenCount")):
            return {}
        name = detail.get("modality")
        if name not in ("TEXT", "IMAGE"):
            return {}
        counts[name] = counts.get(name, 0) + detail["tokenCount"]
    if sum(counts.values()) > inputs:
        return {}
    return counts


def reported_usage(raw):
    """Accept Google's own total. Preserve the provenance of a derived input count."""
    if not isinstance(raw, dict):
        return None
    total, visible, thoughts, tools, cached, prompt = (
        raw.get(key)
        for key in (
            "totalTokenCount",
            "candidatesTokenCount",
            "thoughtsTokenCount",
            "toolUsePromptTokenCount",
            "cachedContentTokenCount",
            "promptTokenCount",
        )
    )
    if not _count(total) or not _count(visible) or tools:
        return None
    if not all(_count(n) for n in (tools, prompt, cached, thoughts) if n is not None):
        return None
    if thoughts is None:
        # A missing thinking count is unambiguous only when nothing is left over.
        if not prompt or total != prompt + visible:
            return None
        thoughts = 0
    inputs = total - visible - thoughts
    if inputs <= 0 or prompt not in (None, 0, inputs) or (cached or 0) > inputs:
        return None
    detail = modalities(raw.get("promptTokensDetails"), inputs)
    return {
        "total_tokens": total,
        "output_tokens": visible,
        "thinking_tokens": thoughts,
        "input_tokens": inputs,
        "input_inferred": prompt != inputs,
        "cached_tokens": cached,
        "image_tokens": detail.get("IMAGE"),
        "text_tokens": detail.get("TEXT"),
    }


def accounting(response):
    """When Google omits cache usage, use standard uncached input rates."""
    raw = response.get("usageMetadata") if isinstance(response, dict) else None
    usage = reported_usage(raw)
    cost = None
    if usage:
        cached = usage["cached_tokens"] or 0
        cost = (
            (usage["input_tokens"] - cached) * INPUT_NUSD
            + cached * CACHED_NUSD
            + (usage["thinking_tokens"] + usage["output_tokens"]) * OUTPUT_NUSD
        )
    return {
        "method": METHOD,
        "source": "usageMetadata" if usage else "unavailable",
        **(
            usage
            or {
                key: None
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "thinking_tokens",
                    "text_tokens",
                    "image_tokens",
                    "cached_tokens",
                    "input_inferred",
                    "total_tokens",
                )
            }
        ),
        "cost_nusd": cost,
        "cost_usd": cost / 1_000_000_000 if cost is not None else None,
        "usd_per_million": {
            "input": INPUT_NUSD / 1000,
            "output": OUTPUT_NUSD / 1000,
            "cached": CACHED_NUSD / 1000,
        },
        "rate_date": "2026-12-14",
        "basis": "Standard USD. Assume uncached input unless Google reports a cache hit. Excludes credits and unreported charges.",
    }
