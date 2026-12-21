#!/usr/bin/env python3
"""Find outlier videos on YouTube, i.e. videos that massively outperform their own channel.

  python3 factory/discover.py "animal facts" "history explained" ... [--per-query 25] [--sort views|relevance|date]
                              [--min-views 100000] [--shorts include|exclude|only] [--out discoveries/<run>]

For every search hit it pulls the channel's recent uploads to get a baseline, then scores:
  outlier       = video views / median views of the channel's recent uploads   (the key "this format works" signal)
  views_per_sub = video views / channel subscribers
Writes candidates.json, candidates.csv and thumbs/<id>.jpg (for the faceless-classifier agents).
No API key needed (uses yt-dlp). Be gentle: YouTube rate-limits aggressive scraping.
"""

import argparse
import csv
import datetime as dt
import json
import os
import pathlib
import shutil
import statistics
import subprocess
import time
import urllib.parse
import urllib.request

YTDLP = shutil.which("yt-dlp", path=os.path.expanduser("~/Library/Python/3.14/bin") + os.pathsep + os.environ["PATH"])
SORT = {"views": "CAMSAhAB", "date": "CAISAhAB", "relevance": "EgIQAQ%3D%3D"}  # all restricted to type=video


def ytj(url, *extra):
    r = subprocess.run([YTDLP, "-J", "--flat-playlist", "--no-warnings", *extra, url], capture_output=True, text=True)
    if r.returncode:
        print("  ! yt-dlp failed:", r.stderr.strip().splitlines()[-1:] or "", flush=True)
        return {}
    return json.loads(r.stdout)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("queries", nargs="+")
    ap.add_argument("--per-query", type=int, default=25)
    ap.add_argument("--sort", choices=SORT, default="views")
    ap.add_argument("--min-views", type=int, default=100_000)
    ap.add_argument("--shorts", choices=["include", "exclude", "only"], default="include")
    ap.add_argument("--baseline-videos", type=int, default=30)
    ap.add_argument("--sleep", type=float, default=1.0)
    ap.add_argument("--out", default=f"discoveries/{dt.datetime.now():%Y%m%d-%H%M}")
    a = ap.parse_args()
    out = pathlib.Path(a.out)
    (out / "thumbs").mkdir(parents=True, exist_ok=True)

    hits = {}
    for q in a.queries:
        url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(q)}&sp={SORT[a.sort]}"
        d = ytj(url, "--playlist-end", str(a.per_query))
        n = 0
        for e in d.get("entries") or []:
            if not e or not e.get("id") or (e.get("view_count") or 0) < a.min_views:
                continue
            dur = e.get("duration") or 0
            is_short = "/shorts/" in (e.get("url") or "") or (0 < dur <= 180)
            if (a.shorts == "exclude" and is_short) or (a.shorts == "only" and not is_short):
                continue
            hits.setdefault(
                e["id"],
                {
                    "id": e["id"],
                    "title": e.get("title"),
                    "views": e.get("view_count"),
                    "duration": dur,
                    "is_short": is_short,
                    "channel": e.get("channel") or e.get("uploader"),
                    "channel_id": e.get("channel_id"),
                    "query": q,
                    "url": f"https://www.youtube.com/watch?v={e['id']}",
                },
            )
            n += 1
        print(f"[search] {q!r}: {n} hits", flush=True)
        time.sleep(a.sleep)

    # channel baselines
    base = {}
    for cid in {h["channel_id"] for h in hits.values() if h["channel_id"]}:
        tab = "shorts" if all(h["is_short"] for h in hits.values() if h["channel_id"] == cid) else "videos"
        d = ytj(f"https://www.youtube.com/channel/{cid}/{tab}", "--playlist-end", str(a.baseline_videos))
        views = [e.get("view_count") for e in (d.get("entries") or []) if e and e.get("view_count")]
        base[cid] = {
            "subs": d.get("channel_follower_count"),
            "median_views": statistics.median(views) if views else None,
            "sampled": len(views),
        }
        print(
            f"[channel] {d.get('channel') or cid}: subs={base[cid]['subs']} median={base[cid]['median_views']}",
            flush=True,
        )
        time.sleep(a.sleep)

    rows = []
    for h in hits.values():
        b = base.get(h["channel_id"], {})
        h["subs"], h["channel_median_views"] = b.get("subs"), b.get("median_views")
        h["outlier"] = round(h["views"] / b["median_views"], 2) if b.get("median_views") else None
        h["views_per_sub"] = round(h["views"] / b["subs"], 2) if b.get("subs") else None
        try:
            urllib.request.urlretrieve(
                f"https://i.ytimg.com/vi/{h['id']}/hqdefault.jpg", out / "thumbs" / f"{h['id']}.jpg"
            )
        except Exception as ex:
            print("  ! thumb", h["id"], ex)
        rows.append(h)
    rows.sort(key=lambda r: r["outlier"] or 0, reverse=True)
    (out / "candidates.json").write_text(json.dumps(rows, indent=2))
    with open(out / "candidates.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["id"])
        w.writeheader()
        w.writerows(rows)
    print(f"\n{len(rows)} candidates -> {out}/candidates.json")
    for r in rows[:15]:
        title = r["title"] or "Untitled"
        print(
            f"  {r['outlier'] or '-':>7}x  {r['views']:>11,}  "
            f"{('SHORT ' if r['is_short'] else '')}{r['channel']}: {title[:70]}"
        )


if __name__ == "__main__":
    main()
