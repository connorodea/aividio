"""Live frontier DirectorBrain implementation backed by OpenRouter (`anthropic/claude-opus-5.5` default).

Provides:
- Strict Pydantic + JSON-Schema validation for every director phase:
  `plan_tasks`, `design_style_frame`, `write_beat_sheet`, `write_motion_code`, and `refine_scene`.
- Deterministic JSON extraction & repair (`parse_and_repair_json`) plus bounded retries with
  error-guided repair turns when an LLM returns malformed JSON, schema violations, or unsafe motion code.
- Fail-closed `CostBudget` reservation / settlement per LLM call (and release on non-retryable failure /
  mark_uncertain on retryable failure) with `CostLogEntry` audit rows carrying `provider_request_id`.
- Fable 5.2-style self-contained HTML5 Canvas / SVG + JS motion-graphics code generation targeting
  Video Studio's zero-network `frame(t, api)` runtime (NEVER Remotion).
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from video_studio.agentic_director.models import (
    BeatItem,
    CostLogEntry,
    DirectorRunSpec,
    SceneKind,
    StoryboardScene,
    StyleFrame,
    TaskItem,
)
from video_studio.agentic_director.motion_sandbox import (
    MotionSandboxError,
    normalize_source_line,
    validate_motion_code,
)
from video_studio.providers.budget import CostBudget

OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_COMMERCIAL_LICENSE = "OpenRouter Commercial API ToS (Anthropic/Frontier Model)"
DEFAULT_REPAIR_MODEL = "anthropic/claude-sonnet-5.5"

# Conservative fallback rates (USD per 1M tokens) used only when OpenRouter omits `usage.cost`.
DEFAULT_INPUT_USD_PER_MTOK = 15.0
DEFAULT_OUTPUT_USD_PER_MTOK = 75.0
SONNET_INPUT_USD_PER_MTOK = 3.0
SONNET_OUTPUT_USD_PER_MTOK = 15.0
DEFAULT_ESTIMATED_USD_PER_CALL = 0.08
DEFAULT_VISION_ESTIMATED_USD_PER_CALL = 0.06

_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_FENCE_RE = re.compile(r"^\s*```(?:json|JSON)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")
_REQUIRED_CORE_PHASES: tuple[tuple[str, str], ...] = (
    ("topic_gate", "Evaluate evergreen topic & knowledge-cutoff gate"),
    ("research", "Gather primary sources & lock style frame"),
    ("beat_sheet", "Author multi-act beat sheet"),
    ("factcheck", "Independent claim verification before narration"),
    ("storyboard", "Build scene storyboard & media policy check"),
    ("narration", "Per-scene narration, word alignment & audio QC"),
    ("assets", "Generate style-consistent AI & archive visuals"),
    ("motion_graphics", "Write & render sandboxed HTML5 Canvas/SVG graphics"),
    ("pixel_review", "Render contact sheets & vision critic passes"),
    ("edit", "Mix multi-act ducked audio & encode TV-range bt709 master"),
    ("final_review", "60-frame overview & whole-video QA review"),
    ("publish_kit", "Build thumbnail, SRT, metadata <=5000 chars & SOURCES.md"),
    ("approval", "Pause at human approval gate"),
)


class BrainError(RuntimeError):
    """Raised when the live director brain cannot complete a structured LLM call."""


class BrainParseError(BrainError):
    """Raised when an LLM response cannot be parsed or repaired into a valid JSON object."""


# ---------- Strict Pydantic schemas for every DirectorBrain call ----------


class _TaskItemSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=24)
    phase: str = Field(min_length=1, max_length=48)
    title: str = Field(min_length=3, max_length=180)


class TaskPlanSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tasks: list[_TaskItemSchema] = Field(min_length=5, max_length=24)


class _PaletteSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    bg: str = Field(default="#0B1120", min_length=4, max_length=32)
    panel: str = Field(default="#1E293B", min_length=4, max_length=32)
    accent: str = Field(default="#F59E0B", min_length=4, max_length=32)
    accent2: str = Field(default="#38BDF8", min_length=4, max_length=32)
    ink: str = Field(default="#F8FAFC", min_length=4, max_length=32)
    muted: str = Field(default="#94A3B8", min_length=4, max_length=32)


class StyleFrameSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=2, max_length=120)
    palette: _PaletteSchema
    font_display: str = Field(min_length=2, max_length=80)
    font_body: str = Field(min_length=2, max_length=80)
    lighting: str = Field(min_length=3, max_length=240)
    illustration_style: str = Field(min_length=3, max_length=300)
    source_line_style: str = Field(default="bottom-left muted caption bar", max_length=160)
    ai_badge_style: str = Field(
        default="top-right high-contrast dark pill (#0B0E14/88% with #F8FAFC text)",
        max_length=160,
    )
    seed: int = Field(default=435, ge=1, le=999_999)


class _BeatItemSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    beat_id: str = Field(min_length=1, max_length=24)
    act_index: int = Field(ge=1, le=12)
    act_mood: str = Field(min_length=2, max_length=80)
    title: str = Field(min_length=2, max_length=120)
    narration: str = Field(min_length=8, max_length=2400)
    scene_kind: SceneKind = "code_graphics"
    visual_intent: str = Field(min_length=3, max_length=500)
    source_line: str | None = Field(default=None, max_length=240)
    data_spec: dict[str, Any] | None = None
    depicts_real_person: bool = False
    licensed_media_source: str | None = Field(default=None, max_length=240)
    reveal_cue_word: str | None = Field(default=None, max_length=64)


class BeatSheetSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(min_length=3, max_length=140)
    beats: list[_BeatItemSchema] = Field(min_length=1, max_length=48)


class MotionCodeSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str = Field(min_length=24, max_length=64_000)
    notes: str = Field(default="", max_length=500)


class ScenePromptRefineSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(min_length=2, max_length=120)
    visual_prompt: str = Field(min_length=8, max_length=1200)
    ai_badge_text: str = Field(default="ILLUSTRATION · AI-GENERATED", max_length=80)
    notes: str = Field(default="", max_length=500)


class VisionCritiqueSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    scores: dict[str, float] = Field(default_factory=dict)
    defects: list[str] = Field(default_factory=list)
    passed: bool | None = None
    action: Literal["keep", "regenerate", "re_edit"] | None = None
    fix_notes: str = ""


class WholeVideoReviewSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    scores: dict[str, float] = Field(default_factory=dict)
    defects: list[str] = Field(default_factory=list)
    passed: bool | None = None
    notes: str = ""


# ---------- JSON extraction & repair ----------


def _extract_balanced_json_object(text: str) -> str | None:
    """Locate the first balanced top-level JSON `{ ... }` object inside free-form text."""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_str = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    return None


def _escape_raw_newlines_in_strings(text: str) -> str:
    """Escape raw literal newlines/tabs/control chars inside JSON string literals."""
    out: list[str] = []
    in_str = False
    escaped = False
    for ch in text:
        if in_str:
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                out.append(ch)
                escaped = True
            elif ch == '"':
                out.append(ch)
                in_str = False
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            else:
                out.append(ch)
        else:
            if ch == '"':
                in_str = True
            out.append(ch)
    return "".join(out)


def parse_and_repair_json(raw: str) -> dict[str, Any]:
    """Parse an LLM JSON response, repairing common fence/wrapper/trailing-comma defects."""
    if not isinstance(raw, str) or not raw.strip():
        raise BrainParseError("LLM returned empty content instead of a JSON object")

    text = raw.strip()
    fence = _FENCE_RE.match(text)
    if fence:
        text = fence.group(1).strip()

    candidates: list[str] = [text]
    extracted = _extract_balanced_json_object(text)
    if extracted and extracted != text:
        candidates.append(extracted)

    last_error: Exception | None = None
    for cand in candidates:
        variants = (
            cand,
            _TRAILING_COMMA_RE.sub(r"\1", cand),
            _TRAILING_COMMA_RE.sub(r"\1", _escape_raw_newlines_in_strings(cand)),
        )
        for variant in variants:
            try:
                parsed = json.loads(variant)
            except json.JSONDecodeError as exc:
                last_error = exc
                continue
            if isinstance(parsed, dict):
                return parsed
            last_error = ValueError(f"Expected JSON object, got {type(parsed).__name__}")

    raise BrainParseError(f"Could not parse JSON object from LLM response: {last_error}")


def estimate_openrouter_cost_usd(
    resp_json: dict[str, Any],
    *,
    fallback_usd: float,
    input_usd_per_mtok: float = DEFAULT_INPUT_USD_PER_MTOK,
    output_usd_per_mtok: float = DEFAULT_OUTPUT_USD_PER_MTOK,
) -> float:
    """Extract settled USD cost from OpenRouter response usage, or compute from token counts."""
    usage = resp_json.get("usage")
    if isinstance(usage, dict):
        for key in ("cost", "total_cost", "cost_usd"):
            raw_cost = usage.get(key)
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost >= 0:
                return round(float(raw_cost), 6)
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        if isinstance(prompt_tokens, (int, float)) and isinstance(completion_tokens, (int, float)):
            computed = (
                float(prompt_tokens) * input_usd_per_mtok + float(completion_tokens) * output_usd_per_mtok
            ) / 1_000_000.0
            return round(max(0.000001, computed), 6)
    return round(float(fallback_usd), 6)


def _extract_message_content(resp_json: dict[str, Any]) -> str:
    choices = resp_json.get("choices")
    if not isinstance(choices, list) or not choices:
        raise BrainParseError("OpenRouter response missing 'choices'")
    msg = (choices[0] or {}).get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        # Some providers return structured content blocks [{"type": "text", "text": "..."}]
        parts = [str(block.get("text", "")) for block in content if isinstance(block, dict)]
        content = "\n".join(parts)
    if not isinstance(content, str) or not content.strip():
        raise BrainParseError("OpenRouter response message content is empty")
    return content


def _schema_response_format(schema_name: str, model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": schema_name,
            "strict": False,
            "schema": model_cls.model_json_schema(),
        },
    }


def _budget_settle(
    budget: CostBudget,
    reservation: Any,
    actual_usd: float,
    *,
    request_id: str,
    meta: dict[str, Any],
) -> None:
    if hasattr(reservation, "idempotency_key"):
        budget.record_request(reservation, provider_request_id=request_id, provider_meta=meta)
        budget.settle(reservation, actual_usd, provider_request_id=request_id, provider_meta=meta)
    else:
        budget.settle(str(reservation.request_id), actual_usd, provider_request_id=request_id)


def _budget_release(budget: CostBudget, reservation: Any, *, reason: str) -> None:
    target = reservation if hasattr(reservation, "idempotency_key") else str(reservation.request_id)
    budget.release(target, reason=reason)


def _budget_mark_uncertain(budget: CostBudget, reservation: Any, *, reason: str) -> None:
    target = reservation if hasattr(reservation, "idempotency_key") else str(reservation.request_id)
    budget.mark_uncertain(target, reason=reason)


def openrouter_chat_json(
    *,
    api_key: str,
    model: str,
    repair_model: str | None = None,
    operation: str,
    schema_name: str,
    schema_model: type[BaseModel],
    system_prompt: str,
    user_content: Any,
    http_client: httpx.Client | None = None,
    budget: CostBudget | None = None,
    cost_log: list[CostLogEntry] | None = None,
    idempotency_prefix: str = "director",
    estimated_usd: float = DEFAULT_ESTIMATED_USD_PER_CALL,
    max_retries: int = 2,
    timeout_s: float = 120.0,
    extra_validator: Any | None = None,
    retry_backoff_s: float = 0.0,
) -> BaseModel:
    """Execute one OpenRouter structured-JSON call with CostBudget reservation, repair & retries.

    Every attempt reserves against `budget` before sending HTTP traffic and settles (or releases on
    non-retryable failure / marks uncertain on retryable transport/5xx failure). If the model emits
    invalid JSON, fails Pydantic schema validation, or fails `extra_validator(parsed_model)`, a
    repair message with the exact validation error is sent on the next retry attempt.
    """
    if not (api_key or "").strip():
        raise BrainError("OpenRouter API key is required for live director calls")

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    client = http_client or httpx.Client(timeout=timeout_s)
    close_after = http_client is None
    use_json_schema = True
    last_err: Exception | None = None

    try:
        for attempt in range(max_retries + 1):
            active_model = (repair_model or model) if attempt >= 1 else model
            call_key = f"{idempotency_prefix}:{operation}:a{attempt}:{uuid.uuid4().hex[:8]}"
            reservation = None
            if budget is not None:
                reservation = budget.reserve(
                    estimated_usd,
                    operation,
                    provider="openrouter",
                    model=active_model,
                    idempotency_key=call_key,
                )

            response_format = (
                _schema_response_format(schema_name, schema_model) if use_json_schema else {"type": "json_object"}
            )
            payload = {
                "model": active_model,
                "temperature": 0.2,
                "response_format": response_format,
                "messages": messages,
            }
            try:
                resp = client.post(
                    OPENROUTER_API_URL,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "X-Title": "Video Studio Agentic Director",
                    },
                    json=payload,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if reservation is not None and budget is not None:
                    _budget_mark_uncertain(budget, reservation, reason=f"transport_error:{exc}")
                last_err = BrainError(f"OpenRouter transport error during {operation}: {exc}")
                if attempt < max_retries:
                    if retry_backoff_s > 0:
                        time.sleep(retry_backoff_s * (attempt + 1))
                    continue
                raise last_err from exc

            # Graceful downgrade if a provider route rejects `json_schema` with HTTP 400
            if resp.status_code == 400 and use_json_schema and "json_schema" in resp.text.lower():
                if reservation is not None and budget is not None:
                    _budget_release(budget, reservation, reason="downgrade_json_schema_to_json_object")
                use_json_schema = False
                if attempt < max_retries:
                    continue

            if resp.status_code in _RETRYABLE_STATUS_CODES:
                if reservation is not None and budget is not None:
                    _budget_release(budget, reservation, reason=f"http_{resp.status_code}")
                last_err = BrainError(f"OpenRouter HTTP {resp.status_code} during {operation}: {resp.text[:240]}")
                if attempt < max_retries:
                    if retry_backoff_s > 0:
                        time.sleep(retry_backoff_s * (attempt + 1))
                    continue
                raise last_err

            if resp.status_code >= 400:
                if reservation is not None and budget is not None:
                    _budget_release(budget, reservation, reason=f"http_{resp.status_code}")
                raise BrainError(f"OpenRouter HTTP {resp.status_code} during {operation}: {resp.text[:300]}")

            try:
                resp_json = resp.json()
            except ValueError as exc:
                if reservation is not None and budget is not None:
                    _budget_mark_uncertain(budget, reservation, reason="invalid_http_json")
                raise BrainParseError(f"OpenRouter returned non-JSON HTTP body during {operation}") from exc

            request_id = str(resp_json.get("id") or resp.headers.get("x-request-id") or f"or_{uuid.uuid4().hex[:12]}")
            is_sonnet = "sonnet" in active_model.lower()
            settled_usd = estimate_openrouter_cost_usd(
                resp_json,
                fallback_usd=estimated_usd,
                input_usd_per_mtok=SONNET_INPUT_USD_PER_MTOK if is_sonnet else DEFAULT_INPUT_USD_PER_MTOK,
                output_usd_per_mtok=SONNET_OUTPUT_USD_PER_MTOK if is_sonnet else DEFAULT_OUTPUT_USD_PER_MTOK,
            )
            if reservation is not None and budget is not None:
                _budget_settle(
                    budget,
                    reservation,
                    settled_usd,
                    request_id=request_id,
                    meta={"commercial_license": OPENROUTER_COMMERCIAL_LICENSE, "commercial_allowed": True},
                )
            if cost_log is not None:
                cost_log.append(
                    CostLogEntry(
                        provider="openrouter",
                        model=active_model,
                        operation=operation,
                        estimated_usd=estimated_usd,
                        settled_usd=settled_usd,
                        provider_request_id=request_id,
                        commercial_license=OPENROUTER_COMMERCIAL_LICENSE,
                        commercial_allowed=True,
                        status="settled",
                        notes=f"attempt={attempt + 1}",
                    )
                )

            try:
                raw_content = _extract_message_content(resp_json)
                parsed_dict = parse_and_repair_json(raw_content)
                validated = schema_model.model_validate(parsed_dict)
                if extra_validator is not None:
                    extra_validator(validated)
                return validated
            except (BrainParseError, ValidationError, MotionSandboxError, ValueError) as exc:
                last_err = exc
                if attempt < max_retries:
                    messages.append({"role": "assistant", "content": locals().get("raw_content", "")[:2000]})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"Your previous JSON failed validation: {exc}\n"
                                "Return ONLY a valid JSON object matching the exact schema with all issues fixed."
                            ),
                        }
                    )
                    continue
                if isinstance(exc, BrainError):
                    raise
                raise BrainParseError(
                    f"Validation failed for {operation} after {attempt + 1} attempt(s): {exc}"
                ) from exc

        raise BrainError(f"OpenRouter call {operation} failed: {last_err}")
    finally:
        if close_after:
            client.close()


# ---------- Live OpenRouterDirectorBrain ----------


class OpenRouterDirectorBrain:
    """Live frontier DirectorBrain implementing ALL `DirectorBrain` methods via OpenRouter.

    Uses `VS_AGENTIC_DIRECTOR_MODEL` (default `anthropic/claude-opus-5.5`), strict JSON schemas,
    retries with validation-error repair, and per-call `CostBudget` reservation/settlement.
    """

    API_URL = OPENROUTER_API_URL

    def __init__(
        self,
        api_key: str,
        *,
        model_name: str = "anthropic/claude-opus-5.5",
        repair_model: str = DEFAULT_REPAIR_MODEL,
        http_client: httpx.Client | None = None,
        budget: CostBudget | None = None,
        cost_log: list[CostLogEntry] | None = None,
        run_id: str | None = None,
        max_retries: int = 2,
        estimated_usd_per_call: float = DEFAULT_ESTIMATED_USD_PER_CALL,
        timeout_s: float = 120.0,
    ) -> None:
        if not (api_key or "").strip():
            raise BrainError("OpenRouterDirectorBrain requires a non-empty api_key")
        self.api_key = api_key.strip()
        self.model_name = model_name
        self.repair_model = (repair_model or DEFAULT_REPAIR_MODEL).strip()
        self._http = http_client
        self._budget = budget
        self._cost_log = cost_log
        self._run_id = run_id or "live"
        self._max_retries = max(0, int(max_retries))
        self._estimated_usd_per_call = float(estimated_usd_per_call)
        self._timeout_s = float(timeout_s)
        self._active_style_frame: StyleFrame | None = None

    def bind_run_context(
        self,
        *,
        budget: CostBudget | None = None,
        cost_log: list[CostLogEntry] | None = None,
        run_id: str | None = None,
    ) -> None:
        """Attach the active run's budget ledger and cost log so every brain call is metered."""
        if budget is not None:
            self._budget = budget
        if cost_log is not None:
            self._cost_log = cost_log
        if run_id is not None:
            self._run_id = run_id

    def _call_schema(
        self,
        *,
        operation: str,
        schema_name: str,
        schema_model: type[BaseModel],
        system: str,
        payload: dict[str, Any],
        extra_validator: Any | None = None,
        model_override: str | None = None,
    ) -> Any:
        return openrouter_chat_json(
            api_key=self.api_key,
            model=model_override or self.model_name,
            repair_model=self.repair_model,
            operation=operation,
            schema_name=schema_name,
            schema_model=schema_model,
            system_prompt=system,
            user_content=json.dumps(payload, ensure_ascii=False),
            http_client=self._http,
            budget=self._budget,
            cost_log=self._cost_log,
            idempotency_prefix=f"brain:{self._run_id}",
            estimated_usd=self._estimated_usd_per_call,
            max_retries=self._max_retries,
            timeout_s=self._timeout_s,
            extra_validator=extra_validator,
        )

    def plan_tasks(self, spec: DirectorRunSpec) -> list[TaskItem]:
        system = (
            "You are the frontier documentary showrunner planning an end-to-end video production loop "
            "(Fable 5.2 methodology). Return ONLY valid JSON matching {tasks: [{id, phase, title}]}. "
            "Include these exact phase names in production order: topic_gate, research, beat_sheet, "
            "factcheck, storyboard, narration, assets, motion_graphics, pixel_review, edit, "
            "final_review, publish_kit, approval. Tailor titles to the brief and format."
        )
        parsed: TaskPlanSchema = self._call_schema(
            operation="director.plan_tasks",
            schema_name="director_task_plan",
            schema_model=TaskPlanSchema,
            system=system,
            payload={
                "brief": spec.brief,
                "format": spec.format,
                "target_duration_s": spec.target_duration_s,
                "budget_usd": spec.budget_usd,
                "style_profile": spec.style_profile,
            },
        )
        tasks = [TaskItem(id=t.id, phase=t.phase, title=t.title) for t in parsed.tasks]
        present = {t.phase for t in tasks}
        next_idx = len(tasks) + 1
        for phase, default_title in _REQUIRED_CORE_PHASES:
            if phase not in present:
                tasks.append(TaskItem(id=f"T{next_idx:02d}", phase=phase, title=default_title))
                next_idx += 1
        return tasks

    def design_style_frame(self, spec: DirectorRunSpec) -> StyleFrame:
        system = (
            "You are an editorial motion-design art director (Vox / Fable 5.2 documentary standard). "
            "Lock ONE consistent style frame for the entire video: rich dark-ink navy or charcoal canvas, "
            "high-contrast warm paper ink, 2 crisp data accents (gold/amber + ice/red), clean serif display "
            "+ sans body typography, and archival engraving/editorial illustration direction. "
            "Return ONLY valid JSON matching {name, palette: {bg, panel, accent, accent2, ink, muted}, "
            "font_display, font_body, lighting, illustration_style, source_line_style, ai_badge_style, seed}."
        )
        parsed: StyleFrameSchema = self._call_schema(
            operation="director.design_style_frame",
            schema_name="director_style_frame",
            schema_model=StyleFrameSchema,
            system=system,
            payload={
                "brief": spec.brief,
                "format": spec.format,
                "style_profile": spec.style_profile,
                "benchmark_profile": spec.benchmark_profile,
            },
        )
        sf = StyleFrame(
            name=parsed.name,
            palette=parsed.palette.model_dump(),
            font_display=parsed.font_display,
            font_body=parsed.font_body,
            lighting=parsed.lighting,
            illustration_style=parsed.illustration_style,
            source_line_style=parsed.source_line_style,
            ai_badge_style=parsed.ai_badge_style,
            seed=parsed.seed,
        )
        self._active_style_frame = sf
        return sf

    def write_beat_sheet(self, spec: DirectorRunSpec, style_frame: StyleFrame) -> tuple[str, list[BeatItem]]:
        self._active_style_frame = style_frame
        target_beats = max(3, min(32, round(spec.target_duration_s / 18)))
        system = (
            "You are an award-winning documentary director writing a Fable 5.2-caliber beat sheet. "
            "Return ONLY valid JSON matching {title, beats: [{beat_id, act_index, act_mood, title, narration, "
            "scene_kind ('code_graphics'|'ai_illustration'|'licensed_archive'|'stock'), visual_intent, "
            "source_line, data_spec, depicts_real_person, licensed_media_source, reveal_cue_word}]}. "
            "Rules: (1) Code-drawn data graphics ('code_graphics') are the backbone — provide concrete numeric "
            "data_spec (chart_type: 'counter'|'bar'|'step_chart'|'hemicycle'|'dot_unit'|'map_dots'|'kinetic_type') "
            "and a verifiable source_line on every data beat. (2) AI illustrations ONLY for generic scenes with "
            "depicts_real_person=false. (3) If depicts_real_person=true, scene_kind MUST be 'licensed_archive' "
            "with a public-domain/cleared licensed_media_source. (4) Organize into 3 distinct musical acts "
            "(act_index 1, 2, 3) with contrasting act_mood. (5) Every reveal_cue_word MUST appear verbatim "
            "in narration. (6) Keep individual still/ai_illustration beats <= 6 seconds (~15 words max per still) "
            "or break longer narration into multiple contrasting visual beats so no still holds static."
        )
        parsed: BeatSheetSchema = self._call_schema(
            operation="director.write_beat_sheet",
            schema_name="director_beat_sheet",
            schema_model=BeatSheetSchema,
            system=system,
            payload={
                "brief": spec.brief,
                "format": spec.format,
                "target_duration_s": spec.target_duration_s,
                "suggested_beat_count": target_beats,
                "style_frame": style_frame.to_dict(),
                "benchmark_profile": spec.benchmark_profile,
            },
        )
        beats = [
            BeatItem(
                beat_id=b.beat_id,
                act_index=b.act_index,
                act_mood=b.act_mood,
                title=b.title,
                narration=b.narration,
                scene_kind=b.scene_kind,
                visual_intent=b.visual_intent,
                source_line=normalize_source_line(b.source_line) or None,
                data_spec=b.data_spec,
                depicts_real_person=b.depicts_real_person,
                licensed_media_source=b.licensed_media_source,
                reveal_cue_word=b.reveal_cue_word,
            )
            for b in parsed.beats
        ]
        return parsed.title, beats

    def write_motion_code(
        self,
        scene: StoryboardScene,
        style_frame: StyleFrame,
        *,
        defects: list[str] | None = None,
        fix_notes: str = "",
        runtime_error: str | None = None,
        console_errors: list[str] | None = None,
    ) -> str:
        self._active_style_frame = style_frame
        system = (
            "You are a broadcast motion-graphics engineer writing a self-contained HTML5 Canvas/SVG + JavaScript "
            "scene module for Video Studio's sandboxed headless Chromium runtime (NEVER Remotion, NEVER React, "
            "NEVER external URLs, NEVER fetch/XHR/WebSocket/eval/Function). "
            'Return ONLY valid JSON: {"code": "...", "notes": "..."}.\n'
            "RUNTIME CONTRACT:\n"
            "Define `function frame(t, api) { ... }` where `t` is scene time in seconds and `api` provides:\n"
            "  - `api.ctx` (2D CanvasRenderingContext2D), `api.canvas`, `api.svg` (overlaid SVG element)\n"
            "  - `api.width`, `api.height`, `api.fps`, `api.duration`, `api.maxReveal`, `api.frameIdx`\n"
            "  - `api.params` (scene data_spec, title, source_line, scene_id)\n"
            "  - `api.words` ([{word, start_s, end_s}]), `api.cues` ([{cue_word, start_s}]), "
            "`api.cueAt(word, fallbackS)` (returns spoken timestamp of a word for kinetic emphasis!)\n"
            "  - `api.palette` ({bg, panel, accent, accent2, ink, muted})\n"
            "  - Easing & chart helpers: `api.clamp(v, a, b)`, `api.lin(t, a, b, from, to)`, "
            "`api.ramp(t, a, b, from, to)`, `api.io(t, a, b, from, to)`, `api.pop(t, at, d)`, "
            "`api.reveal(t, delayFrac, durFrac)` (guaranteed to finish by min(1.2s, 25% of duration)), "
            "`api.kenBurns(t, preset, parallax)`, "
            "`api.fmt(n)`, `api.hemi(n, rows, r0, r1)` (hemicycle seat dot layout).\n"
            "DESIGN & PACING RULES (Fable 5.2 standard):\n"
            "  - Draw crisp, high-contrast typography with generous safe margins (at least 5% padding, "
            "leave bottom 72px clear for the runtime Source bar and top-right clear for any AI badge).\n"
            "  - Never let text wrap off-canvas or overlap numbers/bars/stamps.\n"
            "  - REVEAL TIMING: Entrance animations MUST finish by min(1.2s, 25% of api.duration) (`api.maxReveal`). "
            "The frame MUST NEVER be empty or mostly empty after 0.8s — draw the headline and primary chart/card "
            "structure immediately from t=0..0.8s, and use `api.cueAt(...)` for emphasis highlights rather than "
            "holding a blank canvas waiting for late narration.\n"
            "  - MAX STATIC HOLD: Never hold a visually static frame > 4s — maintain subtle continuous motion "
            "(camera drift, progress accent, animated highlight, or Ken Burns) for the full scene duration.\n"
            "  - Clear/fill background on every `frame(t, api)` call so every frame is pure & deterministic."
        )
        payload: dict[str, Any] = {
            "scene_id": scene.scene_id,
            "revision": scene.revision,
            "title": scene.title,
            "narration_text": scene.narration_text,
            "target_duration_s": scene.target_duration_s,
            "source_line": scene.source_line,
            "data_spec": scene.data_spec,
            "word_timings": scene.word_timings[:60],
            "cue_anchors": scene.cue_anchors,
            "style_frame": style_frame.to_dict(),
        }
        if defects or fix_notes:
            payload["vision_critic_defects"] = list(defects or [])
            payload["vision_critic_fix_notes"] = fix_notes
        if runtime_error or console_errors:
            payload["runtime_error"] = str(runtime_error or "")[:2000]
            payload["console_errors"] = [str(e)[:400] for e in (console_errors or [])[:10]]
        if (defects or fix_notes or runtime_error or console_errors) and scene.motion_code:
            payload["previous_code"] = scene.motion_code[:12_000]

        def _validate_code(model: MotionCodeSchema) -> None:
            validate_motion_code(model.code, require_entry=True)

        is_repair = bool(defects or fix_notes or runtime_error or console_errors or scene.revision > 1)
        op_name = (
            f"director.write_motion_code_repair:{scene.scene_id}:v{scene.revision}"
            if is_repair
            else f"director.write_motion_code:{scene.scene_id}:v{scene.revision}"
        )
        parsed: MotionCodeSchema = self._call_schema(
            operation=op_name,
            schema_name="director_motion_code",
            schema_model=MotionCodeSchema,
            system=system,
            payload=payload,
            extra_validator=_validate_code,
            model_override=self.repair_model if is_repair else None,
        )
        return parsed.code.strip()

    def refine_scene(
        self,
        scene: StoryboardScene,
        defects: list[str],
        fix_notes: str,
        *,
        style_frame: StyleFrame | None = None,
    ) -> StoryboardScene:
        """Feed vision-critic defects back into the director brain to repair the scene."""
        scene.revision += 1
        sf = (
            style_frame
            or self._active_style_frame
            or StyleFrame(
                name="Editorial Navy Data",
                palette={
                    "bg": "#0B1120",
                    "panel": "#1E293B",
                    "accent": "#F59E0B",
                    "accent2": "#38BDF8",
                    "ink": "#F8FAFC",
                    "muted": "#94A3B8",
                },
                font_display="Georgia",
                font_body="Inter",
                lighting="crisp editorial contrast",
                illustration_style="archival engraving",
            )
        )
        scene.data_spec = dict(scene.data_spec)
        scene.data_spec["refined_for_defects"] = list(defects)

        if scene.kind == "code_graphics":
            # Feed defects directly back to write_motion_code so the next Chromium render fixes pixels.
            new_code = self.write_motion_code(scene, sf, defects=defects, fix_notes=fix_notes)
            scene.motion_code = new_code
            return scene

        # AI illustration / video / archive prompt refinement via OpenRouter
        system = (
            "You are a visual director fixing defects caught by a pixel vision critic on a rendered scene. "
            "Rewrite the image prompt and headline so the next generation eliminates every defect. "
            "Never depict any real person with AI. Keep high contrast and uncluttered framing for overlays. "
            "Return ONLY valid JSON: {title, visual_prompt, ai_badge_text, notes}."
        )
        parsed: ScenePromptRefineSchema = self._call_schema(
            operation=f"director.refine_scene:{scene.scene_id}:v{scene.revision}",
            schema_name="director_scene_refine",
            schema_model=ScenePromptRefineSchema,
            system=system,
            payload={
                "scene_id": scene.scene_id,
                "revision": scene.revision,
                "scene_kind": scene.kind,
                "title": scene.title,
                "visual_prompt": scene.visual_prompt or scene.title,
                "defects": list(defects),
                "fix_notes": fix_notes,
                "style_frame": sf.to_dict(),
            },
            model_override=self.repair_model,
        )
        scene.title = parsed.title
        scene.visual_prompt = parsed.visual_prompt
        if scene.ai_generated:
            scene.ai_badge_text = parsed.ai_badge_text or "ILLUSTRATION · AI-GENERATED"
        return scene
