#!/usr/bin/env python3
"""Frames + transcript -> PDF.  python3 factory/make_pdf.py <ingest_dir> <out.pdf> [--every 15]"""

import argparse
import json
import pathlib
from xml.sax.saxutils import escape

from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table

ap = argparse.ArgumentParser()
ap.add_argument("src")
ap.add_argument("out")
ap.add_argument("--every", type=int, default=15)
a = ap.parse_args()
src = pathlib.Path(a.src)
segs = json.loads((src / "transcript/audio.json").read_text())["segments"]
meta = json.loads((src / "meta.json").read_text()) if (src / "meta.json").exists() else {}
stats = json.loads((src / "stats.json").read_text()) if (src / "stats.json").exists() else {}
ss = getSampleStyleSheet()
body = ss["BodyText"]
body.fontSize = 9.5
body.leading = 12
doc = SimpleDocTemplate(a.out, pagesize=landscape(letter), leftMargin=30, rightMargin=30, topMargin=30, bottomMargin=30)
views = meta.get("view_count")
view_label = f"{views:,}" if isinstance(views, (int, float)) else "?"
sub = (
    (
        f"{meta.get('channel', '')} · {view_label} views · "
        f"{meta.get('channel_follower_count') or '?'} subs · "
        f"{stats.get('duration_s', '?')} s · {stats.get('scene_cuts', '?')} cuts "
        f"(avg {stats.get('avg_shot_s', '?')} s) · "
        f"{stats.get('wpm', '?')} wpm · {meta.get('webpage_url', '')}"
    )
    if meta
    else ""
)
el = [
    Paragraph(escape(meta.get("title") or "Reference video"), ss["Title"]),
    Paragraph(escape(sub), body),
    Paragraph(f"One frame every {a.every} s, with the narration spoken in that window.", body),
    Spacer(1, 10),
]
frames = sorted((src / "frames").glob("f_*.jpg"))
portrait = stats.get("aspect") == "9:16"
iw, ih = (101, 180) if portrait else (320, 180)
for i, f in enumerate(frames):
    t0, t1 = i * a.every, (i + 1) * a.every
    txt = escape(" ".join(s["text"].strip() for s in segs if t0 <= s["start"] < t1))
    el.append(
        Table(
            [[Image(str(f), width=iw, height=ih), Paragraph(f"<b>{t0 // 60:02d}:{t0 % 60:02d}</b><br/>{txt}", body)]],
            colWidths=[iw + 10, 720 - iw],
            style=[("VALIGN", (0, 0), (-1, -1), "TOP")],
        )
    )
    el.append(Spacer(1, 6))
doc.build(el)
print("pdf ok:", a.out, len(frames), "frames")
