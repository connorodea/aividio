"""Script generation via an OpenAI-compatible chat completions endpoint: OpenRouter by default, or any other
(OpenAI, DeepSeek, Groq, Ollama, a LiteLLM gateway) with `label`/`name` set by the caller."""

import json
from typing import Annotated

import httpx
from pydantic import BaseModel, BeforeValidator, Field, ValidationError

from video_studio.providers.base import SCRIPT_STYLES, ProviderError, Script

_RETRYABLE_STATUS = frozenset({408, 429})
_REQUEST_TIMEOUT_S = 60.0

_SYSTEM_PROMPT = (
    "You write narration for vertical short-form videos. For the given topic, write a "
    "45-75 second narration and return it as strict JSON with this exact shape: "
    '{"title": str, "sentences": [str], "search_terms": [str]}. '
    '"title": a short, punchy title for the video. "sentences": 5-9 narration lines, '
    "each at most 30 words, in a spoken conversational style, with no emojis and no "
    'stage directions. "search_terms": 3-6 short visual queries for stock footage '
    "matching the beats. Return JSON only, without markdown fences or any other text."
)


def _strip(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


_Title = Annotated[str, BeforeValidator(_strip), Field(min_length=1, max_length=120)]
_Sentence = Annotated[str, BeforeValidator(_strip), Field(min_length=1, max_length=300)]
_Term = Annotated[str, BeforeValidator(_strip), Field(min_length=1, max_length=80)]


class _ScriptPayload(BaseModel):
    title: _Title
    sentences: list[_Sentence] = Field(min_length=3, max_length=12)
    search_terms: list[_Term] = Field(default_factory=list, max_length=8)


class _ParseFailure(Exception):
    """Message content failed JSON parsing or schema validation."""


def _unfence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        first_newline = stripped.find("\n")
        if first_newline != -1:
            stripped = stripped[first_newline + 1 :]
        closing = stripped.rfind("```")
        if closing != -1:
            stripped = stripped[:closing]
    return stripped.strip()


def _parse(content: str) -> _ScriptPayload:
    try:
        data = json.loads(_unfence(content))
    except ValueError as exc:
        raise _ParseFailure(f"invalid JSON: {exc}") from exc
    try:
        return _ScriptPayload.model_validate(data)
    except ValidationError as exc:
        raise _ParseFailure(f"schema validation failed: {exc}") from exc


class OpenRouterScriptProvider:
    name: str

    def __init__(
        self,
        api_key: str,
        model: str,
        client: httpx.Client | None = None,
        base_url: str = "https://openrouter.ai/api/v1",
        *,
        name: str = "openrouter",
        label: str = "OpenRouter",
    ) -> None:
        self.name = name
        self._label = label
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._model = model
        # Local runtimes such as Ollama take no key.
        self._headers = {"X-Title": "Video Studio", **({"Authorization": f"Bearer {api_key}"} if api_key else {})}
        self._client = httpx.Client() if client is None else client

    def generate(self, topic: str, style: str | None = None) -> Script:
        system = f"{_SYSTEM_PROMPT} Write the narration as {SCRIPT_STYLES[style]}." if style else _SYSTEM_PROMPT
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": topic},
        ]
        content = self._request(messages)
        try:
            payload = _parse(content)
        except _ParseFailure as first_failure:
            messages = [
                *messages,
                {"role": "assistant", "content": content},
                {
                    "role": "user",
                    "content": (
                        f"Your previous reply could not be used: {first_failure}. "
                        "Reply again with strict JSON only, exactly the required shape."
                    ),
                },
            ]
            content = self._request(messages)
            try:
                payload = _parse(content)
            except _ParseFailure as second_failure:
                raise ProviderError(
                    f"{self._label} returned an invalid script after retry: {second_failure}",
                    retryable=False,
                ) from second_failure
        return Script(
            title=payload.title,
            sentences=list(payload.sentences),
            search_terms=list(payload.search_terms),
        )

    def _request(self, messages: list[dict[str, str]]) -> str:
        try:
            response = self._client.post(
                self._url,
                headers=self._headers,
                json={
                    "model": self._model,
                    "messages": messages,
                    "response_format": {"type": "json_object"},
                },
                timeout=_REQUEST_TIMEOUT_S,
            )
        except httpx.RequestError as exc:
            raise ProviderError(f"{self._label} request failed: {exc}", retryable=True) from exc

        if response.status_code in _RETRYABLE_STATUS or response.is_server_error:
            raise ProviderError(f"{self._label} responded with HTTP {response.status_code}", retryable=True)
        if response.is_error:
            raise ProviderError(f"{self._label} responded with HTTP {response.status_code}", retryable=False)

        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderError(f"{self._label} response body was not valid JSON", retryable=True) from exc

        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"{self._label} response contained no message content", retryable=True) from exc

        if not isinstance(content, str) or not content.strip():
            raise ProviderError(f"{self._label} returned empty content", retryable=True)
        return content
