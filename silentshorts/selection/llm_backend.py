"""Text-only LLM backend for the moment picker: any OpenAI-compatible server.

Ollama, LM Studio, vLLM, llama.cpp's server, LocalAI and OpenRouter all speak
``POST {base}/chat/completions``. When ``LLM_BASE_URL`` is set (or
``LLM_PROVIDER=openai``), the transcript scoring and detail passes in
``main.get_viral_clips`` go here instead of Gemini, so a self-hosted install
can run the whole pipeline without a Google key.

What stays on Gemini, because it needs a model that can look at frames or a
video file: the layout picker (``layout_picker.py``), the on-screen content
detector (``screencast_layout.py``) and the silent-video path
(``main.get_visual_clips``). Without a Gemini key those degrade the way they
already did: the first two return "none", the third fails the job with a clear
message. Nothing in this module is imported by them.

Structured output: the prompts already spell out the exact JSON shape, so a
plain ``json_object`` mode is enough for most models. The request first asks
for ``json_schema`` (Ollama, vLLM, llama.cpp and LM Studio enforce it); a
server that rejects that field gets the same request again with
``json_object``, then with no ``response_format`` at all. Whatever comes back
is validated with the same pydantic model Gemini's ``response_schema`` uses,
so ``main.py`` sees one shape regardless of provider.
"""
from __future__ import annotations

import json
import os
from typing import Optional, Tuple, Type

import httpx
from pydantic import BaseModel

DEFAULT_MODEL = "llama3.1:8b"
no_thinking: dict = {}  # model -> True once its server said it has no thinking mode
DEFAULT_TIMEOUT = 600.0  # local models on CPU are slow; a scoring batch can take minutes


def provider() -> str:
    """``"openai"`` when a compatible endpoint is configured, else ``"gemini"``."""
    explicit = (os.environ.get("LLM_PROVIDER") or "").strip().lower()
    if explicit in ("openai", "ollama", "local", "openai-compatible"):
        return "openai"
    if explicit == "gemini":
        return "gemini"
    return "openai" if base_url() else "gemini"


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def base_url(language: Optional[str] = None) -> str:
    """The server for ``language``: ``LLM_BASE_URL_HI`` for Hindi when set."""
    if language == "hi" and _env("LLM_BASE_URL_HI"):
        return _env("LLM_BASE_URL_HI").rstrip("/")
    return _env("LLM_BASE_URL").rstrip("/")


def model_name(language: Optional[str] = None) -> str:
    """The model for ``language``: ``LLM_MODEL_HI`` for Hindi when set. This is
    the one place the per-language choice is made; the callers pass the result
    on as ``model=`` and ``generate_json`` finds the matching server from it."""
    if language == "hi" and _env("LLM_MODEL_HI"):
        return _env("LLM_MODEL_HI")
    return _env("LLM_MODEL") or DEFAULT_MODEL


def _base_for_model(model: str) -> str:
    # The Hindi model may live on another server (LLM_BASE_URL_HI).
    hi = _env("LLM_MODEL_HI")
    return base_url("hi") if hi and model == hi else base_url()


def active() -> bool:
    """True when the moment picker should call the OpenAI-compatible server."""
    return provider() == "openai" and bool(base_url())


def describe() -> Optional[dict]:
    """What ``/api/config`` tells the dashboard, or ``None`` when inactive."""
    if not active():
        return None
    return {"provider": "openai", "model": model_name(), "baseUrl": base_url()}


def _timeout() -> float:
    try:
        return float(os.environ.get("LLM_TIMEOUT") or DEFAULT_TIMEOUT)
    except ValueError:
        return DEFAULT_TIMEOUT


def cpu_thread_cap() -> int:
    """Threads a local model should get: LLM_CPU_FRACTION (default 0.7) of the
    cores, at least 1. Not sent with the request: Ollama's /v1 endpoint drops
    ``options.num_thread`` (measured on 0.34), so the doctor prints this for a
    Modelfile ``PARAMETER num_thread`` instead."""
    try:
        fraction = float(os.environ.get("LLM_CPU_FRACTION") or 0.7)
    except ValueError:
        fraction = 0.7
    return max(1, int((os.cpu_count() or 1) * fraction))


def _headers() -> dict:
    # Ollama ignores the key but the OpenAI client convention (and vLLM with
    # --api-key) wants the header present; "ollama" is the documented placeholder.
    key = (os.environ.get("LLM_API_KEY") or "ollama").strip()
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _stream() -> bool:
    """LLM_STREAM=1 streams the completion. Needed behind proxies with an idle
    response timeout (a Cloudflare tunnel cuts at ~100 s with a 524) when the
    model is slower than that to produce a whole answer."""
    return (os.environ.get("LLM_STREAM") or "").strip().lower() in ("1", "true", "yes", "on")


def _reasoning_effort() -> str:
    """LLM_REASONING_EFFORT (e.g. "none") is passed through as the OpenAI
    ``reasoning_effort`` field; "none" turns thinking off on Ollama."""
    return (os.environ.get("LLM_REASONING_EFFORT") or "").strip()


def _collect_stream(resp: httpx.Response) -> dict:
    """Fold an OpenAI SSE stream into the non-streaming response shape. A
    server that ignores ``stream`` and answers with plain JSON is accepted.
    Token usage is only known if the server sends it in the last chunk; else
    the cost report shows 0 tokens (no ``stream_options``: some servers reject it)."""
    if "text/event-stream" not in (resp.headers.get("content-type") or ""):
        resp.read()
        return resp.json()
    parts, usage = [], {}
    for line in resp.iter_lines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            chunk = json.loads(payload)
        except ValueError:
            continue
        if chunk.get("usage"):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            content = (choice.get("delta") or {}).get("content")
            if isinstance(content, str):
                parts.append(content)
    return {"choices": [{"message": {"content": "".join(parts)}}], "usage": usage}


def _client(**kwargs) -> httpx.Client:
    """Factory so tests can swap in ``httpx.MockTransport``."""
    return httpx.Client(timeout=_timeout(), **kwargs)


def _response_formats(schema: Type[BaseModel]):
    name = getattr(schema, "__name__", "response").lower()
    yield {"type": "json_schema",
           "json_schema": {"name": name, "schema": schema.model_json_schema()}}
    yield {"type": "json_object"}
    yield None


def _is_format_rejection(resp: httpx.Response) -> bool:
    if resp.status_code not in (400, 422):
        return False
    body = resp.text.lower()
    return "response_format" in body or "json_schema" in body or "json_object" in body \
        or "format" in body


def generate_json(prompt: str, schema: Type[BaseModel], model: Optional[str] = None,
                  ) -> Tuple[dict, Optional[dict]]:
    """One chat completion that must come back as JSON matching ``schema``.

    Returns ``(parsed_dict, cost_analysis)`` in the exact shape
    ``main._run_gemini_stage`` returns, so the caller does not branch on the
    provider. Raises on HTTP errors, empty bodies and schema violations; the
    retry policy lives in the caller, same as for Gemini.
    """
    from silentshorts.selection import gemini_worker  # local import: keeps this module free of the google SDK

    model = model or model_name()
    url = f"{_base_for_model(model)}/chat/completions"
    messages = [
        {"role": "system", "content": "You answer with a single JSON object and nothing else."},
        {"role": "user", "content": prompt},
    ]
    last_rejection: Optional[str] = None
    with _client() as client:
        for fmt in _response_formats(schema):
            body = {"model": model, "messages": messages, "temperature": 0.2, "stream": _stream()}
            if fmt is not None:
                body["response_format"] = fmt
            effort = _reasoning_effort()
            if effort and not no_thinking.get(model):
                body["reasoning_effort"] = effort
            for _attempt in (1, 2):
                if body["stream"]:
                    with client.stream("POST", url, json=body, headers=_headers()) as resp:
                        if resp.status_code >= 400:
                            resp.read()
                        else:
                            data = _collect_stream(resp)
                else:
                    resp = client.post(url, json=body, headers=_headers())
                # Ollama 400s a reasoning_effort other than "none" on a model with
                # no thinking mode (gemma3): the model is simply not a thinker,
                # so ask again without the field.
                if (resp.status_code == 400 and "reasoning_effort" in body
                        and "support thinking" in resp.text.lower()):
                    no_thinking[model] = True
                    del body["reasoning_effort"]
                    continue
                break
            if fmt is not None and _is_format_rejection(resp):
                # The server does not know this response_format flavour; the
                # next loop iteration asks for a looser one.
                last_rejection = resp.text[:200]
                continue
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"LLM server {resp.status_code} from {url}: {resp.text[:300]}")
            if not body["stream"]:
                data = resp.json()
            break
        else:
            raise RuntimeError(
                f"LLM server rejected every response_format variant: {last_rejection}")

    choices = data.get("choices") or []
    text = ""
    if choices:
        msg = choices[0].get("message") or {}
        text = msg.get("content") or ""
        if isinstance(text, list):  # some servers return content parts
            text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
    parsed = gemini_worker._parse_json_response_text(text)
    # Validate against the same schema Gemini enforces server-side, so a
    # local model that drops a field fails here with a readable error
    # (retried by the caller) instead of deep inside the clip pipeline.
    validated = schema.model_validate(parsed).model_dump()

    usage = data.get("usage") or {}
    cost = {
        "input_tokens": int(usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or 0),
        "thinking_tokens": 0,
        "input_cost": 0.0,
        "output_cost": 0.0,
        "total_cost": 0.0,
        "model": model,
        "price_estimated": False,
        "local": True,
    }
    return validated, cost
