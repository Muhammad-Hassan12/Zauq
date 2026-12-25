"""Request-scoped accounting for successful physical model responses."""
from contextvars import ContextVar

usage_records: ContextVar[list | None] = ContextVar('zauq_usage_records', default=None)


def _valid_nonneg_int(value) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def record_usage(provider: str, model: str, data: dict) -> None:
    records = usage_records.get()
    if records is None:
        return
    usage = data.get('usageMetadata') or data.get('usage') or {}
    if not isinstance(usage, dict):
        usage = {}
    input_tokens = _valid_nonneg_int(usage.get('promptTokenCount', usage.get('prompt_tokens', usage.get('input_tokens'))))
    output_tokens = _valid_nonneg_int(usage.get('candidatesTokenCount', usage.get('completion_tokens', usage.get('output_tokens'))))
    cache_read = _valid_nonneg_int(usage.get('cache_read_input_tokens')) or 0
    cache_creation = _valid_nonneg_int(usage.get('cache_creation_input_tokens')) or 0
    if input_tokens is not None:
        input_tokens += cache_read + cache_creation
    # Gemini thinking tokens are billable output even though they are hidden.
    thoughts_tokens = _valid_nonneg_int(usage.get('thoughtsTokenCount'))
    if output_tokens is not None and thoughts_tokens:
        output_tokens += thoughts_tokens
    records.append({
        'provider': provider,
        'model': model,
        'input_tokens': input_tokens,
        'output_tokens': output_tokens,
        'cache_read_input_tokens': cache_read,
        'cache_creation_input_tokens': cache_creation,
    })
