"""Freeze a visual recipe once. Compile a stable, per-shot request for the local image generator."""

import hashlib
import json
from importlib.resources import files

RENDER = {
    "model": "mflux-community/flux-1-schnell-mflux-q4",
    "revision": "df1dada0a0e25bb8df6e1f7e4664959bf9ab86ce",
    "runtime": "mflux==0.24.0",
    "width": 1024,
    "height": 576,
    "steps": 4,
}


def fingerprint(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def catalog() -> dict[str, str]:
    return json.loads(files(__package__).joinpath("styles.json").read_text(encoding="utf-8"))


def select(episode, style, continuity):
    if not episode.strip() or not continuity.strip():
        raise ValueError("Give the episode an ID and a continuity description")
    recipes = catalog()
    if style not in recipes:
        raise ValueError(f"Unknown style {style!r}. Choose from {sorted(recipes)}.")
    return {
        "version": 1,
        "episode": episode,
        "style": style,
        "visual_recipe": recipes[style],
        "continuity": continuity,
        "render": RENDER.copy(),
    }


def compile_shot(lock, shot):
    required = {"id", "subject", "action", "framing"}
    if set(shot) - required - {"variation"} or required - set(shot):
        raise ValueError("Use id, subject, action, framing and optional variation. Style lives on the episode.")
    if any(not isinstance(shot[k], str) or not shot[k].strip() for k in required):
        raise ValueError("Fill each shot field")
    variation = shot.get("variation", 0)
    if type(variation) is not int or variation < 0:
        raise ValueError("variation must be a nonnegative integer")
    seed = int(fingerprint([lock["episode"], shot["id"], variation])[:8], 16)
    prompt = " ".join(
        [
            lock["visual_recipe"],
            "Continuity: " + lock["continuity"],
            "Subject: " + shot["subject"],
            "Action: " + shot["action"],
            "Composition: " + shot["framing"],
            "Landscape 16:9. Full frame. No lettering, logos or subtitles.",
        ]
    )
    request = fingerprint([fingerprint(lock), seed, prompt])
    return dict(id=shot["id"], seed=seed, prompt=prompt, variation=variation, request_sha256=request)


def compile_book(lock, shots):
    entries = [compile_shot(lock, s) for s in shots]
    if not entries or len({s["id"] for s in entries}) != len(entries):
        raise ValueError("Provide distinct shot IDs within the cut")
    obj = dict(lock=lock, lock_sha256=fingerprint(lock), shots=entries)
    verify_manifest(obj)
    return obj


def verify_manifest(book):
    lock = book["lock"]
    key = fingerprint(lock)
    if book.get("lock_sha256") != key or lock["render"] != RENDER:
        raise ValueError("Style lock or pinned renderer has changed")
    for s in book["shots"]:
        if not s["prompt"].startswith(lock["visual_recipe"] + " Continuity: " + lock["continuity"] + " Subject: ") or s[
            "request_sha256"
        ] != fingerprint([key, s["seed"], s["prompt"]]):
            raise ValueError("Prompt does not match its frozen episode recipe")
