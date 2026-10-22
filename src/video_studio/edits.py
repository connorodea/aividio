"""Pure, index-based caption edits on a canonical Timeline.

This module implements the edit step of the "edit + re-render" loop: a
client describes the caption changes it wants as an :class:`EditRequest`
and :func:`apply_edits` returns a brand-new, fully validated
:class:`Timeline` ready for re-rendering. The input timeline is never
mutated.

Edit indexes address ``Timeline.captions()`` order: captions sorted by
``start_ms`` ascending (ties keep their original item order).
"""

from pydantic import BaseModel, Field, field_validator, model_validator

from .timeline import Caption, CaptionStyle, Timeline


class CaptionEdit(BaseModel):
    """One caption change: ``index`` selects the caption, each optional
    field overrides one aspect of it. At least one optional field must be
    set; ``text`` is whitespace-collapsed before use."""

    index: int = Field(ge=0)
    text: str | None = None
    start_ms: int | None = None
    duration_ms: int | None = Field(default=None, ge=1)

    @field_validator("text")
    @classmethod
    def _collapse_text(cls, value: str | None) -> str | None:
        # Collapse every whitespace run to a single space, then enforce the
        # same 1-200 character limit as the canonical Caption model. The
        # collapsed form is what gets stored, so rendered captions stay tidy.
        if value is None:
            return None
        collapsed = " ".join(value.split())
        if not 1 <= len(collapsed) <= 200:
            raise ValueError("text must be 1-200 characters after whitespace collapse")
        return collapsed

    @model_validator(mode="after")
    def _require_change(self) -> "CaptionEdit":
        if self.text is None and self.start_ms is None and self.duration_ms is None:
            raise ValueError(
                "caption edit must set at least one of text, start_ms, duration_ms"
            )
        return self


class EditRequest(BaseModel):
    """A batch of caption edits (applied atomically) plus an optional
    whole-track replacement of the caption style."""

    captions: list[CaptionEdit] = Field(min_length=1, max_length=500)
    caption_style: CaptionStyle | None = None

    @model_validator(mode="after")
    def _require_unique_indexes(self) -> "EditRequest":
        indexes = [edit.index for edit in self.captions]
        if len(set(indexes)) != len(indexes):
            duplicates = sorted({i for i in indexes if indexes.count(i) > 1})
            raise ValueError(f"duplicate caption indexes: {duplicates}")
        return self


def apply_edits(tl: Timeline, req: EditRequest) -> Timeline:
    """Apply ``req`` to ``tl`` and return a new, fully validated Timeline.

    ``tl`` is left untouched: non-caption items, assets and geometry carry
    over unchanged, item positions are preserved, and ``caption_style`` is
    replaced when provided. Raises ValueError naming the offending caption
    index when an edit targets an unknown index, moves a caption to a
    negative start, ends a caption after ``tl.duration_ms``, or would leave
    the caption track with overlapping captions.
    """
    original = tl.captions()  # sorted by start_ms; edit indexes address this
    for edit in req.captions:
        if edit.index >= len(original):
            raise ValueError(
                f"unknown caption index {edit.index} "
                f"(timeline has {len(original)} captions)"
            )

    merged: dict[int, Caption] = {}
    for edit in req.captions:
        base = original[edit.index]
        start = edit.start_ms if edit.start_ms is not None else base.start_ms
        duration = edit.duration_ms if edit.duration_ms is not None else base.duration_ms
        if start < 0:
            raise ValueError(f"caption index {edit.index}: start_ms must be >= 0")
        if start + duration > tl.duration_ms:
            raise ValueError(
                f"caption index {edit.index} ends at {start + duration} ms, "
                f"after the timeline duration of {tl.duration_ms} ms"
            )
        text = edit.text if edit.text is not None else base.text
        merged[edit.index] = Caption(text=text, start_ms=start, duration_ms=duration)

    track = [merged.get(i, original[i]) for i in range(len(original))]

    # Overlap check on the final track. Every caption has positive length,
    # so comparing each caption with its successor in start order is enough
    # to detect any overlapping pair.
    order = sorted(range(len(track)), key=lambda i: track[i].start_ms)
    for prev, cur in zip(order, order[1:], strict=False):
        if track[cur].start_ms < track[prev].start_ms + track[prev].duration_ms:
            raise ValueError(
                f"caption indexes {prev} and {cur} overlap after the edit"
            )

    # Swap edited captions back into their original item positions; every
    # non-caption item is carried over untouched. Sorting the caption item
    # positions by start_ms mirrors tl.captions(), which aligns track
    # indexes (edit indexes) with item positions.
    positions = sorted(
        (p for p, item in enumerate(tl.items) if item.type == "caption"),
        key=lambda p: tl.items[p].start_ms,
    )
    by_position = {positions[i]: merged[i] for i in merged}
    new_items = [
        by_position.get(pos, item) if item.type == "caption" else item
        for pos, item in enumerate(tl.items)
    ]

    # Rebuild through the constructor so the result genuinely re-validates.
    return Timeline(
        version=tl.version,
        width=tl.width,
        height=tl.height,
        fps=tl.fps,
        duration_ms=tl.duration_ms,
        assets=list(tl.assets),
        items=new_items,
        caption_style=req.caption_style if req.caption_style is not None else tl.caption_style,
    )
