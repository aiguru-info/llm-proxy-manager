"""Collect native Ollama stream usage separately from client delivery."""


def stream_kwargs(model: str, extra: dict) -> dict:
    if not model.startswith("ollama/"):
        return extra
    options = {**(extra.get("stream_options") or {}), "include_usage": True}
    return {**extra, "stream_options": options}


def client_chunk(model: str, chunk, include_usage: bool):
    """Called after accounting. Drop only the empty usage trailer."""
    if include_usage or not model.startswith("ollama/"):
        return chunk
    if not any(
        choice.finish_reason or choice.delta.model_dump(exclude_none=True)
        for choice in chunk.choices
    ):
        return None
    # A provider may attach the counts to a content, tool or finish chunk.
    result = chunk.model_copy()
    del result.usage
    return result
