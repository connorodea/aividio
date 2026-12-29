"""Per-day warming routines. Pure planning — no IO."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Routine:
    day: int
    scroll_feed_seconds: int
    likes: int
    follows: int
    story_views: int
    save_posts: int
    comments: int
    post_a_story: bool
    headless_ok: bool


ROUTINES: dict[int, Routine] = {
    1: Routine(1, scroll_feed_seconds=300, likes=0, follows=0, story_views=0, save_posts=0, comments=0, post_a_story=False, headless_ok=False),
    2: Routine(2, scroll_feed_seconds=480, likes=3, follows=0, story_views=5, save_posts=0, comments=0, post_a_story=False, headless_ok=True),
    3: Routine(3, scroll_feed_seconds=480, likes=6, follows=5, story_views=5, save_posts=0, comments=0, post_a_story=False, headless_ok=True),
    4: Routine(4, scroll_feed_seconds=600, likes=4, follows=2, story_views=4, save_posts=2, comments=1, post_a_story=False, headless_ok=True),
    5: Routine(5, scroll_feed_seconds=540, likes=8, follows=3, story_views=3, save_posts=1, comments=0, post_a_story=False, headless_ok=True),
    6: Routine(6, scroll_feed_seconds=420, likes=6, follows=2, story_views=4, save_posts=1, comments=0, post_a_story=True, headless_ok=True),
    7: Routine(7, scroll_feed_seconds=360, likes=5, follows=2, story_views=3, save_posts=1, comments=1, post_a_story=False, headless_ok=True),
}
