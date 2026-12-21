import pathlib
import sys

import soundfile as sf
from kokoro_onnx import Kokoro

d = pathlib.Path(__file__).parent
k = Kokoro(str(d / "kokoro-v1.0.onnx"), str(d / "voices-v1.0.bin"))
voice, speed = sys.argv[1], float(sys.argv[2])
for line in sys.stdin:
    if not line.strip():
        continue
    out, text = line.rstrip("\n").split("\t", 1)
    s, sr = k.create(text, voice=voice, speed=speed, lang="en-us")
    sf.write(out, s, sr)
    print(out, round(len(s) / sr, 2), flush=True)
