#!/usr/bin/env python3
"""Deepgram Aura narration.
Usage: python3 narrate.py script.txt out_dir [--voice aura-2-orion-en]
Splits the script on blank lines and writes one MP3 per paragraph.
Needs DEEPGRAM_API_KEY in the environment.
"""
import os
import sys
import json
import urllib.request
import pathlib
import argparse

p = argparse.ArgumentParser()
p.add_argument("script")
p.add_argument("out")
p.add_argument("--voice", default="aura-2-aries-en")
a = p.parse_args()

key = os.environ.get("DEEPGRAM_API_KEY")
if not key:
    sys.exit("Set DEEPGRAM_API_KEY first.")

text = pathlib.Path(a.script).read_text()
paras = [x.strip() for x in text.split("\n\n") if x.strip()]
out = pathlib.Path(a.out)
out.mkdir(parents=True, exist_ok=True)

for i, para in enumerate(paras, 1):
    req = urllib.request.Request(
        f"https://api.deepgram.com/v1/speak?model={a.voice}&encoding=mp3",
        data=json.dumps({"text": para}).encode(),
        headers={"Authorization": f"Token {key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as r:
        (out / f"{i:03d}.mp3").write_bytes(r.read())
    print(f"[{i}/{len(paras)}] done")
