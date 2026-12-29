"""Multi-episode faceless series arc DAG planner, lore guard, bridge builder, and playlist optimizer.

Implements priority-tie-broken Kahn topological arc ordering with minimal cycle witness discovery,
YouTube official Series Playlist exclusivity locks, cross-episode canonical entity/fact consistency
auditing with 3-gram repetition detection, tight timestamp-budgeted recap/cliffhanger handoff
bridges, Beta-smoothed Markov session-continuation watch-time optimization, and SQLite WAL
persistence with HMAC-SHA256 receipts.
"""

from __future__ import annotations

import errno
import hashlib
import heapq
import hmac
import json
import math
import os
import re
import sqlite3
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

EpisodeFormat = Literal["shorts", "longform"]
LoreViolationKind = Literal["fact_contradiction", "premature_entity_reference", "premise_repetition"]
LoreSeverity = Literal["WARN", "BLOCK"]
LoreStatus = Literal["PASS", "WARN", "BLOCK"]

MAX_SERIES_EPISODES: int = 200
EXACT_DP_EPISODE_LIMIT: int = 15
MIN_SIGNING_KEY_BYTES: int = 16
REPETITION_JACCARD_WARN_THRESHOLD: float = 0.45
MAX_RECAP_WORDS: int = 12
MAX_RECAP_DURATION_S: float = 3.0
MAX_CLIFFHANGER_WORDS: int = 18

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
_WORD_TOKEN_RE = re.compile(r"[a-z0-9]+")
_FLUFF_PREFIX_RE = re.compile(
    r"^(?:"
    r"welcome\s+back(?:\s+guys|\s+everyone|\s+folks)?|"
    r"hey\s+(?:guys|everyone|folks)|"
    r"hello\s+(?:guys|everyone|folks)|"
    r"in\s+the\s+(?:last|previous)\s+(?:video|episode|part)|"
    r"previously\s+on(?:\s+this\s+series)?"
    r")[\s!,:.;-]*",
    re.IGNORECASE,
)


class SeriesPlannerError(Exception):
    """Base exception for episodic series arc planning and playlist optimization."""

    status_code: int = 400

    def __init__(
        self,
        detail: str,
        *,
        status_code: int | None = None,
        cycle_witness: tuple[str, ...] | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code
        self.cycle_witness = cycle_witness


class SeriesPlannerValidationError(SeriesPlannerError):
    """Raised when series DAG topology, lore rules, path safety, or receipts fail validation (422)."""

    status_code: int = 422


class SeriesNotFoundError(SeriesPlannerError):
    """Raised when a tenant-scoped series plan does not exist (404)."""

    status_code: int = 404


class SeriesMembershipConflictError(SeriesPlannerError):
    """Raised on official Series Playlist video exclusivity or idempotency conflicts (409)."""

    status_code: int = 409


def _validate_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not _SAFE_IDENT_RE.match(value):
        raise SeriesPlannerValidationError(f"Invalid {field_name}: must match safe identifier syntax")
    return value


def _validate_video_id(value: str) -> str:
    if not isinstance(value, str) or not _SAFE_VIDEO_ID_RE.match(value):
        raise SeriesPlannerValidationError(f"Invalid video_id {value!r}")
    return value


def _normalize_signing_key(signing_key: bytes | str) -> bytes:
    if isinstance(signing_key, str):
        raw = signing_key.encode("utf-8")
    elif isinstance(signing_key, (bytes, bytearray, memoryview)):
        raw = bytes(signing_key)
    else:
        raise SeriesPlannerValidationError("signing_key must be bytes or str")
    if len(raw) < MIN_SIGNING_KEY_BYTES:
        raise SeriesPlannerValidationError(f"signing_key must be at least {MIN_SIGNING_KEY_BYTES} bytes")
    return raw


def _assert_no_symlink_chain(path: Path, *, check_sqlite_sidecars: bool = False) -> Path:
    expanded = Path(os.path.abspath(os.fspath(path)))
    cursor = expanded
    visited: list[Path] = []
    while True:
        visited.append(cursor)
        parent = cursor.parent
        if parent == cursor:
            break
        cursor = parent
    for candidate in reversed(visited):
        if candidate.is_symlink():
            raise SeriesPlannerValidationError(f"Symlink component rejected in path: {candidate}")

    if expanded.exists():
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(os.fspath(expanded), flags)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EPERM, errno.EACCES):
                raise SeriesPlannerValidationError(f"Refusing unsafe or symlink target: {expanded}") from exc
            raise SeriesPlannerValidationError(f"Unable to open path safely: {expanded}") from exc
        else:
            os.close(fd)

    if check_sqlite_sidecars:
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(f"{expanded}{suffix}")
            if sidecar.is_symlink():
                raise SeriesPlannerValidationError(f"Symlink SQLite sidecar rejected: {sidecar}")

    return expanded


class EpisodeSpec(BaseModel):
    """Candidate episode node in a multi-part series or anthology playlist."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    episode_id: str
    video_id: str
    title: str = Field(min_length=1, max_length=160)
    synopsis: str = Field(min_length=1, max_length=4000)
    script_text: str = Field(default="", max_length=50_000)
    prerequisite_episode_ids: tuple[str, ...] = ()
    priority: int = Field(default=100, ge=0, le=100_000)
    expected_watch_minutes: float = Field(default=1.0, gt=0.0, le=600.0)
    key_takeaway: str = Field(default="", max_length=500)
    next_tease: str = Field(default="", max_length=500)
    claimed_facts: dict[str, dict[str, str | int | float]] = Field(default_factory=dict)

    @field_validator("episode_id")
    @classmethod
    def _check_episode_id(cls, value: str) -> str:
        return _validate_identifier(value, "episode_id")

    @field_validator("video_id")
    @classmethod
    def _check_video_id(cls, value: str) -> str:
        return _validate_video_id(value)

    @field_validator("prerequisite_episode_ids")
    @classmethod
    def _check_prereqs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        deduped: list[str] = []
        seen: set[str] = set()
        for item in value:
            clean = _validate_identifier(item, "prerequisite_episode_id")
            if clean not in seen:
                seen.add(clean)
                deduped.append(clean)
        return tuple(deduped)


class OrderedEpisode(BaseModel):
    """Topologically ordered episode assigned canonical Part k/N numbering."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    episode_id: str
    video_id: str
    part_number: int
    total_parts: int
    part_label: str
    formatted_title: str
    prerequisite_episode_ids: tuple[str, ...]
    priority: int
    expected_watch_minutes: float


class SeriesArcPlan(BaseModel):
    """Verified multi-episode topological arc plan and content hash."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    series_id: str
    playlist_title: str
    format_kind: EpisodeFormat
    is_official_series_playlist: bool
    ordered_episodes: tuple[OrderedEpisode, ...]
    arc_sha256: str


class CanonicalEntityRecord(BaseModel):
    """Series-wide canonical lore record with introduction gate and immutable facts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    entity_id: str
    canonical_name: str = Field(min_length=1, max_length=160)
    aliases: tuple[str, ...] = ()
    established_in_episode: str
    spoiler_strict: bool = True
    immutable_facts: dict[str, str | int | float] = Field(default_factory=dict)

    @field_validator("entity_id")
    @classmethod
    def _check_entity_id(cls, value: str) -> str:
        return _validate_identifier(value, "entity_id")

    @field_validator("established_in_episode")
    @classmethod
    def _check_established_ep(cls, value: str) -> str:
        return _validate_identifier(value, "established_in_episode")


class LoreFinding(BaseModel):
    """Single canonical contradiction, premature spoiler, or 3-gram repetition finding."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: LoreViolationKind
    severity: LoreSeverity
    episode_id: str
    entity_id: str | None = None
    attribute_key: str | None = None
    expected_value: str | None = None
    actual_value: str | None = None
    jaccard_3gram: float | None = None
    detail: str


class LoreConsistencyReport(BaseModel):
    """Aggregate lore consistency report across an ordered series arc."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    status: LoreStatus
    findings: tuple[LoreFinding, ...]
    max_consecutive_jaccard_3gram: float


class EpisodeHandoffBridge(BaseModel):
    """Timestamp- and word-budgeted recap hook and cliffhanger outro CTA for Part k/N."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    episode_id: str
    part_number: int
    total_parts: int
    recap_hook_text: str | None = None
    estimated_recap_duration_s: float = 0.0
    cliffhanger_outro_cta: str | None = None


class TransitionObservation(BaseModel):
    """Historical next-video continuation counts between adjacent playlist episodes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    from_episode_id: str
    to_episode_id: str
    starts: int = Field(ge=0)
    continuations: int = Field(ge=0)

    @field_validator("from_episode_id", "to_episode_id")
    @classmethod
    def _check_ep_ids(cls, value: str) -> str:
        return _validate_identifier(value, "episode_id")


class PlaylistOptimizationResult(BaseModel):
    """Optimal prerequisite-valid playlist entry order maximizing expected session watch time."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ordered_episode_ids: tuple[str, ...]
    ordered_video_ids: tuple[str, ...]
    expected_session_watch_minutes: float
    step_continuation_probabilities: tuple[float, ...]


class SeriesPlanReceipt(BaseModel):
    """Tamper-evident HMAC-SHA256 receipt binding a persisted series arc and playlist optimization."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt_id: str
    tenant_id: str
    series_id: str
    arc_sha256: str
    format_kind: EpisodeFormat
    is_official_series_playlist: bool
    episode_count: int
    lore_status: LoreStatus
    expected_session_watch_minutes: float
    ordered_video_ids: tuple[str, ...]
    key_id: str
    created_at_unix: int
    signature_hex: str


class StoredSeriesBundle(BaseModel):
    """Verified persisted bundle loaded from SeriesPlaylistStore."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    arc: SeriesArcPlan
    lore_report: LoreConsistencyReport
    bridges: tuple[EpisodeHandoffBridge, ...]
    optimization: PlaylistOptimizationResult
    receipt: SeriesPlanReceipt


def _find_minimal_cycle_witness(
    remaining_nodes: set[str],
    dependents: Mapping[str, Sequence[str]],
) -> tuple[str, ...]:
    best_cycle: tuple[str, ...] | None = None

    for start in sorted(remaining_nodes):
        if start in dependents.get(start, ()):
            cand = (start, start)
            if best_cycle is None or (len(cand), cand) < (len(best_cycle), best_cycle):
                best_cycle = cand
            continue

        parent: dict[str, str] = {}
        queue: deque[str] = deque()
        for nxt in sorted(v for v in dependents.get(start, ()) if v in remaining_nodes):
            parent[nxt] = start
            queue.append(nxt)

        found_for_start: list[str] | None = None
        while queue:
            curr = queue.popleft()
            if curr == start:
                path_rev = [start]
                step = parent[start]
                while step != start:
                    path_rev.append(step)
                    step = parent[step]
                path_rev.append(start)
                found_for_start = list(reversed(path_rev))
                break
            for nxt in sorted(v for v in dependents.get(curr, ()) if v in remaining_nodes):
                if nxt == start and start not in parent:
                    parent[start] = curr
                    queue.appendleft(start)
                    break
                if nxt not in parent:
                    parent[nxt] = curr
                    queue.append(nxt)

        if found_for_start is not None:
            ring = found_for_start[:-1]
            min_idx = min(range(len(ring)), key=lambda i: ring[i])
            rotated = tuple(ring[min_idx:] + ring[:min_idx] + [ring[min_idx]])
            if best_cycle is None or (len(rotated), rotated) < (len(best_cycle), best_cycle):
                best_cycle = rotated

    assert best_cycle is not None
    return best_cycle


def _compute_arc_sha256(
    *,
    series_id: str,
    playlist_title: str,
    format_kind: EpisodeFormat,
    is_official_series_playlist: bool,
    ordered_episodes: Sequence[OrderedEpisode],
) -> str:
    payload = {
        "format_kind": format_kind,
        "is_official_series_playlist": is_official_series_playlist,
        "ordered_episodes": [
            {
                "episode_id": ep.episode_id,
                "expected_watch_minutes": round(ep.expected_watch_minutes, 6),
                "part_number": ep.part_number,
                "prerequisite_episode_ids": list(ep.prerequisite_episode_ids),
                "priority": ep.priority,
                "video_id": ep.video_id,
            }
            for ep in ordered_episodes
        ],
        "playlist_title": playlist_title,
        "series_id": series_id,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def validate_and_order_series_arc(
    *,
    series_id: str,
    playlist_title: str,
    format_kind: EpisodeFormat,
    episodes: Sequence[EpisodeSpec],
    is_official_series_playlist: bool = True,
    existing_official_video_registry: Mapping[str, str] | None = None,
) -> SeriesArcPlan:
    """Order an episodic series via priority-tie-broken Kahn sort and enforce official exclusivity."""
    clean_series_id = _validate_identifier(series_id, "series_id")
    clean_title = playlist_title.strip() if isinstance(playlist_title, str) else ""
    if not clean_title or len(clean_title) > 150:
        raise SeriesPlannerValidationError("playlist_title must be 1..150 non-whitespace characters")
    if format_kind not in ("shorts", "longform"):
        raise SeriesPlannerValidationError(f"Unsupported format_kind: {format_kind}")
    if not episodes or len(episodes) > MAX_SERIES_EPISODES:
        raise SeriesPlannerValidationError(f"Series must contain 1..{MAX_SERIES_EPISODES} episodes")

    ep_map: dict[str, EpisodeSpec] = {}
    seen_videos: set[str] = set()
    for ep in episodes:
        if ep.episode_id in ep_map:
            raise SeriesPlannerValidationError(f"Duplicate episode_id {ep.episode_id} in series")
        if ep.video_id in seen_videos:
            raise SeriesPlannerValidationError(f"Duplicate video_id {ep.video_id} within same series")
        ep_map[ep.episode_id] = ep
        seen_videos.add(ep.video_id)

        if is_official_series_playlist and existing_official_video_registry is not None:
            owner_series = existing_official_video_registry.get(ep.video_id)
            if owner_series is not None and owner_series != clean_series_id:
                raise SeriesMembershipConflictError(
                    f"video_id {ep.video_id} already belongs to official series playlist {owner_series}"
                )

    dependents: dict[str, list[str]] = {ep_id: [] for ep_id in ep_map}
    in_degree: dict[str, int] = {ep_id: 0 for ep_id in ep_map}

    for ep in episodes:
        for prereq_id in ep.prerequisite_episode_ids:
            if prereq_id not in ep_map:
                raise SeriesPlannerValidationError(
                    f"Episode {ep.episode_id} references unknown prerequisite {prereq_id}"
                )
            dependents[prereq_id].append(ep.episode_id)
            in_degree[ep.episode_id] += 1

    ready_heap: list[tuple[int, str]] = []
    for ep_id, deg in in_degree.items():
        if deg == 0:
            heapq.heappush(ready_heap, (ep_map[ep_id].priority, ep_id))

    sorted_ids: list[str] = []
    while ready_heap:
        _, curr_id = heapq.heappop(ready_heap)
        sorted_ids.append(curr_id)
        for dep_id in dependents[curr_id]:
            in_degree[dep_id] -= 1
            if in_degree[dep_id] == 0:
                heapq.heappush(ready_heap, (ep_map[dep_id].priority, dep_id))

    if len(sorted_ids) < len(episodes):
        remaining = set(ep_map.keys()) - set(sorted_ids)
        witness = _find_minimal_cycle_witness(remaining, dependents)
        chain_str = " -> ".join(witness)
        raise SeriesPlannerValidationError(
            f"Prerequisite dependency cycle detected: {chain_str}",
            cycle_witness=witness,
        )

    total_parts = len(sorted_ids)
    ordered_items: list[OrderedEpisode] = []
    for idx, ep_id in enumerate(sorted_ids, start=1):
        spec = ep_map[ep_id]
        part_label = f"Part {idx}/{total_parts}"
        ordered_items.append(
            OrderedEpisode(
                episode_id=spec.episode_id,
                video_id=spec.video_id,
                part_number=idx,
                total_parts=total_parts,
                part_label=part_label,
                formatted_title=f"{spec.title} ({part_label})",
                prerequisite_episode_ids=spec.prerequisite_episode_ids,
                priority=spec.priority,
                expected_watch_minutes=spec.expected_watch_minutes,
            )
        )

    digest = _compute_arc_sha256(
        series_id=clean_series_id,
        playlist_title=clean_title,
        format_kind=format_kind,
        is_official_series_playlist=is_official_series_playlist,
        ordered_episodes=ordered_items,
    )
    return SeriesArcPlan(
        series_id=clean_series_id,
        playlist_title=clean_title,
        format_kind=format_kind,
        is_official_series_playlist=is_official_series_playlist,
        ordered_episodes=tuple(ordered_items),
        arc_sha256=digest,
    )


def _facts_match(expected: str | int | float, actual: str | int | float) -> bool:
    if (
        not isinstance(expected, bool)
        and not isinstance(actual, bool)
        and isinstance(expected, (int, float))
        and isinstance(actual, (int, float))
    ):
        return math.isclose(float(expected), float(actual), rel_tol=1e-6, abs_tol=1e-6)
    return str(expected).strip().casefold() == str(actual).strip().casefold()


def _word_3grams(text: str) -> set[tuple[str, str, str]]:
    tokens = _WORD_TOKEN_RE.findall(text.lower())
    if len(tokens) < 3:
        return set()
    return {(tokens[i], tokens[i + 1], tokens[i + 2]) for i in range(len(tokens) - 2)}


def _mentions_entity(text: str, record: CanonicalEntityRecord) -> bool:
    names = (record.canonical_name, *record.aliases)
    for name in names:
        cleaned = name.strip()
        if not cleaned:
            continue
        pattern = re.compile(rf"\b{re.escape(cleaned)}\b", re.IGNORECASE)
        if pattern.search(text):
            return True
    return False


def audit_series_lore_consistency(
    *,
    arc: SeriesArcPlan,
    episodes: Sequence[EpisodeSpec],
    lore_ledger: Sequence[CanonicalEntityRecord],
    repetition_warn_threshold: float = REPETITION_JACCARD_WARN_THRESHOLD,
) -> LoreConsistencyReport:
    """Audit ordered episodes against canonical lore facts, spoiler gates, and 3-gram repetition."""
    if not math.isfinite(repetition_warn_threshold) or not (0.05 <= repetition_warn_threshold <= 0.99):
        raise SeriesPlannerValidationError("repetition_warn_threshold must lie in [0.05, 0.99]")

    part_by_ep: dict[str, int] = {item.episode_id: item.part_number for item in arc.ordered_episodes}
    spec_by_ep: dict[str, EpisodeSpec] = {ep.episode_id: ep for ep in episodes}
    for ordered_ep in arc.ordered_episodes:
        if ordered_ep.episode_id not in spec_by_ep:
            raise SeriesPlannerValidationError(f"Missing EpisodeSpec for ordered episode {ordered_ep.episode_id}")

    entity_by_id: dict[str, CanonicalEntityRecord] = {}
    for rec in lore_ledger:
        if rec.entity_id in entity_by_id:
            raise SeriesPlannerValidationError(f"Duplicate entity_id {rec.entity_id} in lore_ledger")
        if rec.established_in_episode not in part_by_ep:
            raise SeriesPlannerValidationError(
                f"Entity {rec.entity_id} established_in_episode={rec.established_in_episode} is not in arc"
            )
        entity_by_id[rec.entity_id] = rec

    findings: list[LoreFinding] = []
    seen_ad_hoc_facts: dict[tuple[str, str], tuple[str | int | float, str]] = {}

    for ordered_ep in arc.ordered_episodes:
        ep = spec_by_ep[ordered_ep.episode_id]
        ep_part = ordered_ep.part_number
        combined_prose = f"{ep.synopsis}\n{ep.script_text}"

        # 1. Premature spoiler / unintroduced entity check across prose and claimed_facts
        for rec in lore_ledger:
            intro_part = part_by_ep[rec.established_in_episode]
            if ep_part < intro_part and (rec.entity_id in ep.claimed_facts or _mentions_entity(combined_prose, rec)):
                sev: LoreSeverity = "BLOCK" if rec.spoiler_strict else "WARN"
                findings.append(
                    LoreFinding(
                        kind="premature_entity_reference",
                        severity=sev,
                        episode_id=ep.episode_id,
                        entity_id=rec.entity_id,
                        detail=(
                            f"Entity {rec.canonical_name!r} referenced in Part {ep_part} before "
                            f"introduction in {rec.established_in_episode} (Part {intro_part})"
                        ),
                    )
                )

        # 2. Canonical & cross-episode fact contradiction check
        for ent_id, claims in ep.claimed_facts.items():
            rec = entity_by_id.get(ent_id)
            for attr_key, claimed_val in claims.items():
                if rec is not None and attr_key in rec.immutable_facts:
                    canon_val = rec.immutable_facts[attr_key]
                    if not _facts_match(canon_val, claimed_val):
                        findings.append(
                            LoreFinding(
                                kind="fact_contradiction",
                                severity="BLOCK",
                                episode_id=ep.episode_id,
                                entity_id=ent_id,
                                attribute_key=attr_key,
                                expected_value=str(canon_val),
                                actual_value=str(claimed_val),
                                detail=(
                                    f"Episode {ep.episode_id} claims {ent_id}.{attr_key}={claimed_val!r}, "
                                    f"contradicting canonical value {canon_val!r}"
                                ),
                            )
                        )
                prior = seen_ad_hoc_facts.get((ent_id, attr_key))
                if prior is None:
                    seen_ad_hoc_facts[(ent_id, attr_key)] = (claimed_val, ep.episode_id)
                else:
                    prior_val, prior_ep = prior
                    if (rec is None or attr_key not in rec.immutable_facts) and not _facts_match(
                        prior_val, claimed_val
                    ):
                        findings.append(
                            LoreFinding(
                                kind="fact_contradiction",
                                severity="BLOCK",
                                episode_id=ep.episode_id,
                                entity_id=ent_id,
                                attribute_key=attr_key,
                                expected_value=str(prior_val),
                                actual_value=str(claimed_val),
                                detail=(
                                    f"Episode {ep.episode_id} claims {ent_id}.{attr_key}={claimed_val!r}, "
                                    f"contradicting {prior_ep} value {prior_val!r}"
                                ),
                            )
                        )

    # 3. Consecutive episode 3-gram premise repetition audit
    max_jaccard = 0.0
    ordered_specs = [spec_by_ep[item.episode_id] for item in arc.ordered_episodes]
    for prev_ep, curr_ep in zip(ordered_specs, ordered_specs[1:], strict=False):
        prev_grams = _word_3grams(f"{prev_ep.synopsis} {prev_ep.script_text}")
        curr_grams = _word_3grams(f"{curr_ep.synopsis} {curr_ep.script_text}")
        union_len = len(prev_grams | curr_grams)
        jacc = (len(prev_grams & curr_grams) / float(union_len)) if union_len > 0 else 0.0
        if jacc > max_jaccard:
            max_jaccard = jacc
        if jacc > repetition_warn_threshold:
            findings.append(
                LoreFinding(
                    kind="premise_repetition",
                    severity="WARN",
                    episode_id=curr_ep.episode_id,
                    jaccard_3gram=round(jacc, 6),
                    detail=(
                        f"Consecutive episodes {prev_ep.episode_id} -> {curr_ep.episode_id} share "
                        f"jaccard_3gram={jacc:.3f} > {repetition_warn_threshold:.2f}"
                    ),
                )
            )

    has_block = any(f.severity == "BLOCK" for f in findings)
    has_warn = any(f.severity == "WARN" for f in findings)
    status: LoreStatus = "BLOCK" if has_block else ("WARN" if has_warn else "PASS")
    return LoreConsistencyReport(
        passed=not has_block,
        status=status,
        findings=tuple(findings),
        max_consecutive_jaccard_3gram=round(max_jaccard, 6),
    )


def _strip_fluff_and_trim_words(raw_text: str, max_words: int) -> str:
    cleaned = raw_text.strip()
    while True:
        updated = _FLUFF_PREFIX_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    words = [w.strip(".,;:!?\"'()[]{}") for w in cleaned.split()]
    words = [w for w in words if w]
    if not words:
        return "key revelation"
    return " ".join(words[:max_words])


def build_episode_handoff_bridges(
    *,
    arc: SeriesArcPlan,
    episodes: Sequence[EpisodeSpec],
    words_per_sec: float = 4.0,
) -> tuple[EpisodeHandoffBridge, ...]:
    """Generate <=12-word / <=3.0s zero-fluff recap hooks and <=18-word cliffhanger outros."""
    if not math.isfinite(words_per_sec) or words_per_sec < 2.0 or words_per_sec > 8.0:
        raise SeriesPlannerValidationError("words_per_sec must be between 2.0 and 8.0")

    spec_by_ep = {ep.episode_id: ep for ep in episodes}
    for item in arc.ordered_episodes:
        if item.episode_id not in spec_by_ep:
            raise SeriesPlannerValidationError(f"Missing EpisodeSpec for {item.episode_id}")

    max_recap_words = min(MAX_RECAP_WORDS, max(3, int(math.floor(MAX_RECAP_DURATION_S * words_per_sec))))
    total = len(arc.ordered_episodes)
    bridges: list[EpisodeHandoffBridge] = []

    for idx, ordered_item in enumerate(arc.ordered_episodes):
        part_k = ordered_item.part_number
        curr_spec = spec_by_ep[ordered_item.episode_id]

        recap_text: str | None = None
        recap_dur = 0.0
        if part_k >= 2:
            prev_spec = spec_by_ep[arc.ordered_episodes[idx - 1].episode_id]
            source_summary = prev_spec.key_takeaway or prev_spec.synopsis or prev_spec.title
            prefix = f"Part {part_k - 1}:"
            body_budget = max(1, max_recap_words - 2)
            body = _strip_fluff_and_trim_words(source_summary, body_budget)
            recap_text = f"{prefix} {body}."
            word_count = len(recap_text.split())
            recap_dur = round(float(word_count) / words_per_sec, 3)

        outro_cta: str | None = None
        if part_k < total:
            next_spec = spec_by_ep[arc.ordered_episodes[idx + 1].episode_id]
            raw_tease = curr_spec.next_tease or next_spec.title
            cta_prefix = f"Watch Part {part_k + 1} in the pinned playlist:"
            tease_budget = MAX_CLIFFHANGER_WORDS - len(cta_prefix.split())
            tease_body = _strip_fluff_and_trim_words(raw_tease, tease_budget)
            outro_cta = f"{cta_prefix} {tease_body}."

        bridges.append(
            EpisodeHandoffBridge(
                episode_id=ordered_item.episode_id,
                part_number=part_k,
                total_parts=total,
                recap_hook_text=recap_text,
                estimated_recap_duration_s=recap_dur,
                cliffhanger_outro_cta=outro_cta,
            )
        )

    return tuple(bridges)


def _build_beta_transition_lookup(
    episode_ids: Sequence[str],
    transitions: Sequence[TransitionObservation],
    alpha_prior: float,
    beta_prior: float,
) -> dict[tuple[str, str], float]:
    if not math.isfinite(alpha_prior) or alpha_prior <= 0.0 or not math.isfinite(beta_prior) or beta_prior <= 0.0:
        raise SeriesPlannerValidationError("Beta priors alpha_prior and beta_prior must be strictly positive")

    valid_ids = set(episode_ids)
    agg_starts: dict[tuple[str, str], int] = {}
    agg_cont: dict[tuple[str, str], int] = {}

    for obs in transitions:
        if obs.continuations > obs.starts:
            raise SeriesPlannerValidationError(
                f"Transition {obs.from_episode_id}->{obs.to_episode_id} continuations={obs.continuations} "
                f"exceeds starts={obs.starts}"
            )
        if obs.from_episode_id not in valid_ids or obs.to_episode_id not in valid_ids:
            raise SeriesPlannerValidationError("TransitionObservation references unknown episode_id")
        pair = (obs.from_episode_id, obs.to_episode_id)
        agg_starts[pair] = agg_starts.get(pair, 0) + obs.starts
        agg_cont[pair] = agg_cont.get(pair, 0) + obs.continuations

    default_prob = alpha_prior / (alpha_prior + beta_prior)
    lookup: dict[tuple[str, str], float] = {}
    for u in episode_ids:
        for v in episode_ids:
            if u == v:
                continue
            starts = agg_starts.get((u, v), 0)
            cont = agg_cont.get((u, v), 0)
            if starts == 0:
                lookup[(u, v)] = default_prob
            else:
                lookup[(u, v)] = (float(cont) + alpha_prior) / (float(starts) + alpha_prior + beta_prior)
    return lookup


def compute_expected_session_watch_minutes(
    *,
    ordered_episode_ids: Sequence[str],
    episodes: Sequence[EpisodeSpec],
    transitions: Sequence[TransitionObservation] = (),
    alpha_prior: float = 2.0,
    beta_prior: float = 2.0,
) -> float:
    """Evaluate E[WatchMinutes] = sum_k (prod_{j<k} P_continue(ep_j -> ep_{j+1})) * E[watch_min(ep_k)]."""
    if not ordered_episode_ids:
        raise SeriesPlannerValidationError("ordered_episode_ids cannot be empty")
    spec_by_id = {ep.episode_id: ep for ep in episodes}
    if len(set(ordered_episode_ids)) != len(ordered_episode_ids):
        raise SeriesPlannerValidationError("ordered_episode_ids contains duplicate episodes")
    for ep_id in ordered_episode_ids:
        if ep_id not in spec_by_id:
            raise SeriesPlannerValidationError(f"Unknown episode_id {ep_id}")

    pos = {ep_id: idx for idx, ep_id in enumerate(ordered_episode_ids)}
    for ep_id in ordered_episode_ids:
        for prereq in spec_by_id[ep_id].prerequisite_episode_ids:
            if prereq not in pos or pos[prereq] >= pos[ep_id]:
                raise SeriesPlannerValidationError(f"Ordering violates prerequisite {prereq} -> {ep_id}")

    prob_lookup = _build_beta_transition_lookup(
        list(spec_by_id.keys()),
        transitions,
        alpha_prior,
        beta_prior,
    )

    survival = 1.0
    total_watch = 0.0
    for idx, ep_id in enumerate(ordered_episode_ids):
        if idx > 0:
            prev_id = ordered_episode_ids[idx - 1]
            survival *= prob_lookup[(prev_id, ep_id)]
        total_watch += survival * spec_by_id[ep_id].expected_watch_minutes
    return total_watch


def optimize_playlist_entry_order(
    *,
    episodes: Sequence[EpisodeSpec],
    transitions: Sequence[TransitionObservation] = (),
    alpha_prior: float = 2.0,
    beta_prior: float = 2.0,
) -> PlaylistOptimizationResult:
    """Maximize expected cumulative session watch minutes across prerequisite-valid orderings."""
    # First verify DAG validity (cycles, dangling prereqs, duplicates) via Kahn planner
    validate_and_order_series_arc(
        series_id="opt_probe",
        playlist_title="Optimization Probe",
        format_kind="longform",
        episodes=episodes,
        is_official_series_playlist=False,
    )

    sorted_specs = sorted(episodes, key=lambda ep: (ep.priority, ep.episode_id))
    n = len(sorted_specs)
    id_to_idx = {ep.episode_id: i for i, ep in enumerate(sorted_specs)}
    prob_lookup = _build_beta_transition_lookup(
        [ep.episode_id for ep in sorted_specs],
        transitions,
        alpha_prior,
        beta_prior,
    )

    prereq_masks = [0] * n
    for i, ep in enumerate(sorted_specs):
        mask = 0
        for prereq_id in ep.prerequisite_episode_ids:
            mask |= 1 << id_to_idx[prereq_id]
        prereq_masks[i] = mask

    watch_mins = [ep.expected_watch_minutes for ep in sorted_specs]
    p_matrix = [
        [0.0 if i == j else prob_lookup[(sorted_specs[i].episode_id, sorted_specs[j].episode_id)] for j in range(n)]
        for i in range(n)
    ]

    if n <= EXACT_DP_EPISODE_LIMIT:
        full_mask = (1 << n) - 1
        memo: dict[tuple[int, int], tuple[float, tuple[int, ...]]] = {}

        def _solve(placed_mask: int, last_idx: int) -> tuple[float, tuple[int, ...]]:
            if placed_mask == full_mask:
                return (0.0, ())
            state = (placed_mask, last_idx)
            cached = memo.get(state)
            if cached is not None:
                return cached

            best_val = -1.0
            best_tail: tuple[int, ...] = ()
            for nxt in range(n):
                if (placed_mask >> nxt) & 1:
                    continue
                if (prereq_masks[nxt] & placed_mask) != prereq_masks[nxt]:
                    continue
                sub_val, sub_tail = _solve(placed_mask | (1 << nxt), nxt)
                immediate = watch_mins[nxt] + sub_val
                cand_val = immediate if last_idx < 0 else (p_matrix[last_idx][nxt] * immediate)
                if cand_val > best_val + 1e-12:
                    best_val = cand_val
                    best_tail = (nxt, *sub_tail)

            res = (best_val, best_tail)
            memo[state] = res
            return res

        _, chosen_indices = _solve(0, -1)
    else:
        # Beam search fallback for large anthologies (> 15 episodes)
        beam_width = 64
        beam: list[tuple[float, float, int, tuple[int, ...]]] = [(0.0, 1.0, 0, ())]
        for _ in range(n):
            next_beam: list[tuple[float, float, int, tuple[int, ...]]] = []
            for acc_watch, survival, mask, seq in beam:
                for nxt in range(n):
                    if (mask >> nxt) & 1:
                        continue
                    if (prereq_masks[nxt] & mask) != prereq_masks[nxt]:
                        continue
                    next_surv = survival if not seq else (survival * p_matrix[seq[-1]][nxt])
                    next_watch = acc_watch + next_surv * watch_mins[nxt]
                    next_beam.append((next_watch, next_surv, mask | (1 << nxt), (*seq, nxt)))
            next_beam.sort(key=lambda item: (-item[0], item[3]))
            beam = next_beam[:beam_width]
        chosen_indices = beam[0][3]

    ordered_ep_ids = tuple(sorted_specs[i].episode_id for i in chosen_indices)
    ordered_vid_ids = tuple(sorted_specs[i].video_id for i in chosen_indices)
    step_probs = tuple(
        round(p_matrix[chosen_indices[k - 1]][chosen_indices[k]], 6) for k in range(1, len(chosen_indices))
    )
    exact_watch = compute_expected_session_watch_minutes(
        ordered_episode_ids=ordered_ep_ids,
        episodes=episodes,
        transitions=transitions,
        alpha_prior=alpha_prior,
        beta_prior=beta_prior,
    )
    return PlaylistOptimizationResult(
        ordered_episode_ids=ordered_ep_ids,
        ordered_video_ids=ordered_vid_ids,
        expected_session_watch_minutes=round(exact_watch, 6),
        step_continuation_probabilities=step_probs,
    )


def _receipt_canonical_bytes(
    *,
    receipt_id: str,
    tenant_id: str,
    series_id: str,
    arc_sha256: str,
    format_kind: EpisodeFormat,
    is_official_series_playlist: bool,
    episode_count: int,
    lore_status: LoreStatus,
    expected_session_watch_minutes: float,
    ordered_video_ids: Sequence[str],
    key_id: str,
    created_at_unix: int,
) -> bytes:
    payload = {
        "arc_sha256": arc_sha256,
        "created_at_unix": created_at_unix,
        "episode_count": episode_count,
        "expected_session_watch_minutes": round(expected_session_watch_minutes, 6),
        "format_kind": format_kind,
        "is_official_series_playlist": is_official_series_playlist,
        "key_id": key_id,
        "lore_status": lore_status,
        "ordered_video_ids": list(ordered_video_ids),
        "receipt_id": receipt_id,
        "series_id": series_id,
        "tenant_id": tenant_id,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_series_plan_receipt(
    *,
    receipt_id: str,
    tenant_id: str,
    arc: SeriesArcPlan,
    lore_status: LoreStatus,
    optimization: PlaylistOptimizationResult,
    signing_key: bytes | str,
    key_id: str = "series-key-v1",
    created_at_unix: int | None = None,
) -> SeriesPlanReceipt:
    """Sign a tamper-evident HMAC-SHA256 receipt over a verified SeriesArcPlan and playlist order."""
    key_bytes = _normalize_signing_key(signing_key)
    clean_receipt = _validate_identifier(receipt_id, "receipt_id")
    clean_tenant = _validate_identifier(tenant_id, "tenant_id")
    clean_key_id = _validate_identifier(key_id, "key_id")
    ts = int(time.time()) if created_at_unix is None else int(created_at_unix)

    msg = _receipt_canonical_bytes(
        receipt_id=clean_receipt,
        tenant_id=clean_tenant,
        series_id=arc.series_id,
        arc_sha256=arc.arc_sha256,
        format_kind=arc.format_kind,
        is_official_series_playlist=arc.is_official_series_playlist,
        episode_count=len(arc.ordered_episodes),
        lore_status=lore_status,
        expected_session_watch_minutes=optimization.expected_session_watch_minutes,
        ordered_video_ids=optimization.ordered_video_ids,
        key_id=clean_key_id,
        created_at_unix=ts,
    )
    sig = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()
    return SeriesPlanReceipt(
        receipt_id=clean_receipt,
        tenant_id=clean_tenant,
        series_id=arc.series_id,
        arc_sha256=arc.arc_sha256,
        format_kind=arc.format_kind,
        is_official_series_playlist=arc.is_official_series_playlist,
        episode_count=len(arc.ordered_episodes),
        lore_status=lore_status,
        expected_session_watch_minutes=round(optimization.expected_session_watch_minutes, 6),
        ordered_video_ids=optimization.ordered_video_ids,
        key_id=clean_key_id,
        created_at_unix=ts,
        signature_hex=sig,
    )


def verify_series_plan_receipt(receipt: SeriesPlanReceipt, *, signing_key: bytes | str) -> bool:
    """Verify a SeriesPlanReceipt HMAC-SHA256 signature in constant time; raise 422 on tamper."""
    key_bytes = _normalize_signing_key(signing_key)
    msg = _receipt_canonical_bytes(
        receipt_id=receipt.receipt_id,
        tenant_id=receipt.tenant_id,
        series_id=receipt.series_id,
        arc_sha256=receipt.arc_sha256,
        format_kind=receipt.format_kind,
        is_official_series_playlist=receipt.is_official_series_playlist,
        episode_count=receipt.episode_count,
        lore_status=receipt.lore_status,
        expected_session_watch_minutes=receipt.expected_session_watch_minutes,
        ordered_video_ids=receipt.ordered_video_ids,
        key_id=receipt.key_id,
        created_at_unix=receipt.created_at_unix,
    )
    expected = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, receipt.signature_hex):
        raise SeriesPlannerValidationError("SeriesPlanReceipt HMAC signature verification failed")
    return True


class SeriesPlaylistStore:
    """SQLite WAL store enforcing series arc integrity, official video_id exclusivity, and HMAC receipts."""

    def __init__(
        self,
        *,
        db_path: Path | str,
        signing_key: bytes | str,
        key_id: str = "series-key-v1",
    ) -> None:
        self._db_path = _assert_no_symlink_chain(Path(db_path), check_sqlite_sidecars=True)
        self._signing_key = _normalize_signing_key(signing_key)
        self._key_id = _validate_identifier(key_id, "key_id")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def __repr__(self) -> str:
        return f"SeriesPlaylistStore(db_path={str(self._db_path)!r}, key_id={self._key_id!r}, signing_key='[REDACTED]')"

    def __str__(self) -> str:
        return self.__repr__()

    def _connect(self) -> sqlite3.Connection:
        _assert_no_symlink_chain(self._db_path, check_sqlite_sidecars=True)
        conn = sqlite3.connect(os.fspath(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS series_arc_plans (
                    tenant_id TEXT NOT NULL,
                    series_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    receipt_id TEXT NOT NULL,
                    arc_sha256 TEXT NOT NULL,
                    format_kind TEXT NOT NULL,
                    is_official INTEGER NOT NULL,
                    episode_count INTEGER NOT NULL,
                    lore_status TEXT NOT NULL,
                    expected_session_watch_minutes REAL NOT NULL,
                    ordered_video_ids_json TEXT NOT NULL,
                    arc_json TEXT NOT NULL,
                    lore_report_json TEXT NOT NULL,
                    bridges_json TEXT NOT NULL,
                    optimization_json TEXT NOT NULL,
                    key_id TEXT NOT NULL,
                    created_at_unix INTEGER NOT NULL,
                    signature_hex TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, series_id),
                    UNIQUE (tenant_id, idempotency_key)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS official_series_video_locks (
                    tenant_id TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    series_id TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, video_id),
                    FOREIGN KEY (tenant_id, series_id)
                        REFERENCES series_arc_plans(tenant_id, series_id)
                        ON DELETE CASCADE
                );
                """
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def pragmas_snapshot(self) -> dict[str, int | str]:
        conn = self._connect()
        try:
            journal = str(conn.execute("PRAGMA journal_mode;").fetchone()[0])
            busy = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
            return {"journal_mode": journal, "busy_timeout": busy, "foreign_keys": fk}
        finally:
            conn.close()

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> SeriesPlanReceipt:
        ordered_vids = tuple(json.loads(str(row["ordered_video_ids_json"])))
        return SeriesPlanReceipt(
            receipt_id=str(row["receipt_id"]),
            tenant_id=str(row["tenant_id"]),
            series_id=str(row["series_id"]),
            arc_sha256=str(row["arc_sha256"]),
            format_kind=row["format_kind"],
            is_official_series_playlist=bool(int(row["is_official"])),
            episode_count=int(row["episode_count"]),
            lore_status=row["lore_status"],
            expected_session_watch_minutes=float(row["expected_session_watch_minutes"]),
            ordered_video_ids=ordered_vids,
            key_id=str(row["key_id"]),
            created_at_unix=int(row["created_at_unix"]),
            signature_hex=str(row["signature_hex"]),
        )

    def save_series_plan(
        self,
        *,
        tenant_id: str,
        series_id: str,
        playlist_title: str,
        format_kind: EpisodeFormat,
        episodes: Sequence[EpisodeSpec],
        lore_ledger: Sequence[CanonicalEntityRecord] = (),
        transitions: Sequence[TransitionObservation] = (),
        is_official_series_playlist: bool = True,
        idempotency_key: str,
        created_at_unix: int | None = None,
    ) -> tuple[SeriesPlanReceipt, bool]:
        """Validate, optimize, lock official video_ids, and persist a series plan idempotently."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_series = _validate_identifier(series_id, "series_id")
        clean_idem = _validate_identifier(idempotency_key, "idempotency_key")

        arc = validate_and_order_series_arc(
            series_id=clean_series,
            playlist_title=playlist_title,
            format_kind=format_kind,
            episodes=episodes,
            is_official_series_playlist=is_official_series_playlist,
        )
        lore_report = audit_series_lore_consistency(
            arc=arc,
            episodes=episodes,
            lore_ledger=lore_ledger,
        )
        if not lore_report.passed:
            raise SeriesPlannerValidationError("Series lore consistency check returned BLOCK")

        bridges = build_episode_handoff_bridges(arc=arc, episodes=episodes)
        optimization = optimize_playlist_entry_order(episodes=episodes, transitions=transitions)
        receipt = sign_series_plan_receipt(
            receipt_id=f"serrcpt_{uuid.uuid4().hex[:20]}",
            tenant_id=clean_tenant,
            arc=arc,
            lore_status=lore_report.status,
            optimization=optimization,
            signing_key=self._signing_key,
            key_id=self._key_id,
            created_at_unix=created_at_unix,
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT * FROM series_arc_plans WHERE tenant_id = ? AND series_id = ?;",
                (clean_tenant, clean_series),
            ).fetchone()
            if existing is not None:
                if str(existing["idempotency_key"]) == clean_idem and str(existing["arc_sha256"]) == arc.arc_sha256:
                    stored_rcpt = self._row_to_receipt(existing)
                    verify_series_plan_receipt(stored_rcpt, signing_key=self._signing_key)
                    conn.execute("COMMIT;")
                    return (stored_rcpt, True)
                conn.execute("ROLLBACK;")
                raise SeriesMembershipConflictError(
                    f"Conflicting series plan already exists for series_id={clean_series}"
                )

            existing_idem = conn.execute(
                "SELECT * FROM series_arc_plans WHERE tenant_id = ? AND idempotency_key = ?;",
                (clean_tenant, clean_idem),
            ).fetchone()
            if existing_idem is not None:
                conn.execute("ROLLBACK;")
                raise SeriesMembershipConflictError(f"idempotency_key {clean_idem} already bound to another series")

            if is_official_series_playlist:
                for ep in arc.ordered_episodes:
                    locked = conn.execute(
                        "SELECT series_id FROM official_series_video_locks WHERE tenant_id = ? AND video_id = ?;",
                        (clean_tenant, ep.video_id),
                    ).fetchone()
                    if locked is not None and str(locked["series_id"]) != clean_series:
                        conn.execute("ROLLBACK;")
                        raise SeriesMembershipConflictError(
                            f"video_id {ep.video_id} is already locked to official series {locked['series_id']}"
                        )

            bridges_payload = json.dumps([b.model_dump() for b in bridges], separators=(",", ":"))
            conn.execute(
                """
                INSERT INTO series_arc_plans (
                    tenant_id, series_id, idempotency_key, receipt_id, arc_sha256,
                    format_kind, is_official, episode_count, lore_status,
                    expected_session_watch_minutes, ordered_video_ids_json,
                    arc_json, lore_report_json, bridges_json, optimization_json,
                    key_id, created_at_unix, signature_hex
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    clean_tenant,
                    clean_series,
                    clean_idem,
                    receipt.receipt_id,
                    receipt.arc_sha256,
                    receipt.format_kind,
                    1 if receipt.is_official_series_playlist else 0,
                    receipt.episode_count,
                    receipt.lore_status,
                    receipt.expected_session_watch_minutes,
                    json.dumps(list(receipt.ordered_video_ids), separators=(",", ":")),
                    arc.model_dump_json(),
                    lore_report.model_dump_json(),
                    bridges_payload,
                    optimization.model_dump_json(),
                    receipt.key_id,
                    receipt.created_at_unix,
                    receipt.signature_hex,
                ),
            )

            if is_official_series_playlist:
                for ep in arc.ordered_episodes:
                    conn.execute(
                        """
                        INSERT INTO official_series_video_locks (tenant_id, video_id, series_id)
                        VALUES (?, ?, ?);
                        """,
                        (clean_tenant, ep.video_id, clean_series),
                    )

            conn.execute("COMMIT;")
            return (receipt, False)
        except SeriesPlannerError:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise SeriesPlannerError(f"Database failure saving series plan: {exc}") from exc
        finally:
            conn.close()

    def get_series_plan(self, *, tenant_id: str, series_id: str) -> StoredSeriesBundle:
        """Load and verify a tenant-isolated series bundle and its HMAC receipt."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_series = _validate_identifier(series_id, "series_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM series_arc_plans WHERE tenant_id = ? AND series_id = ?;",
                (clean_tenant, clean_series),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise SeriesNotFoundError(f"No series plan found for series_id={clean_series}")

        receipt = self._row_to_receipt(row)
        verify_series_plan_receipt(receipt, signing_key=self._signing_key)

        try:
            arc = SeriesArcPlan.model_validate_json(str(row["arc_json"]))
            lore_report = LoreConsistencyReport.model_validate_json(str(row["lore_report_json"]))
            raw_bridges = json.loads(str(row["bridges_json"]))
            bridges = tuple(EpisodeHandoffBridge.model_validate(item) for item in raw_bridges)
            optimization = PlaylistOptimizationResult.model_validate_json(str(row["optimization_json"]))
        except Exception as exc:
            raise SeriesPlannerValidationError("Stored series plan JSON failed schema validation") from exc

        recomputed_sha = _compute_arc_sha256(
            series_id=arc.series_id,
            playlist_title=arc.playlist_title,
            format_kind=arc.format_kind,
            is_official_series_playlist=arc.is_official_series_playlist,
            ordered_episodes=arc.ordered_episodes,
        )
        if recomputed_sha != receipt.arc_sha256 or arc.arc_sha256 != receipt.arc_sha256:
            raise SeriesPlannerValidationError("Stored series arc hash mismatch detected")
        if abs(round(optimization.expected_session_watch_minutes, 6) - receipt.expected_session_watch_minutes) > 1e-6:
            raise SeriesPlannerValidationError("Stored session watch-time mismatch detected")

        return StoredSeriesBundle(
            arc=arc,
            lore_report=lore_report,
            bridges=bridges,
            optimization=optimization,
            receipt=receipt,
        )
