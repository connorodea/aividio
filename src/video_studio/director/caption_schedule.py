"""Schedule phrase captions without overlapping when ASR timestamps collapse."""


def aligned_caption_intervals(
    chunks: list[str], starts: list[int], end_ms: int, min_ms: int
) -> list[tuple[str, int, int]]:
    """Combine phrases sharing a timestamp or lacking enough display time.

    Starts are ordered, clamped to the narration line by the caller. Preserve
    every phrase in order, never invent a one-millisecond overlap, and leave
    genuinely too-short single cues for the existing timing gate to reject.
    """
    groups: list[tuple[str, int]] = []
    for text, start in zip(chunks, starts, strict=True):
        if groups and start - groups[-1][1] < min_ms:
            previous, first = groups.pop()
            groups.append((f"{previous} {text}", first))
        else:
            groups.append((text, start))
    if len(groups) > 1 and end_ms - groups[-1][1] < min_ms:
        last, _ = groups.pop()
        previous, first = groups.pop()
        groups.append((f"{previous} {last}", first))
    return [
        (text, start, (groups[i + 1][1] if i + 1 < len(groups) else end_ms) - start)
        for i, (text, start) in enumerate(groups)
    ]
