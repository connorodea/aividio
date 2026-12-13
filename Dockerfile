FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg espeak-ng nodejs npm \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv PATH=/opt/venv/bin:$PATH \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright/browsers \
    VS_PLAYWRIGHT_MODULE=/opt/playwright/node_modules/@playwright/test/index.mjs
RUN mkdir -p /opt/playwright && cd /opt/playwright \
 && npm install --no-audit --no-fund @playwright/test@1.64.1 \
 && ./node_modules/.bin/playwright install --with-deps --only-shell chromium \
 && chmod -R a+rX /opt/playwright \
 && rm -rf /var/lib/apt/lists/* /root/.npm
# Sculta (GPL-3.0-or-later) runs strictly as an unmodified external subprocess from /opt/sculta (never vendored or
# imported into video_studio). Pinned to sculta-3d@0.4.6 and verified by SHA-256 before extraction.
RUN mkdir -p /opt/sculta \
 && python -c "import urllib.request as u; u.urlretrieve('https://registry.npmjs.org/sculta-3d/-/sculta-3d-0.4.6.tgz', '/tmp/sculta-3d-0.4.6.tgz')" \
 && echo "b9b839d7802572881ad0e5f0371e60c4f2e6b358c25f07c55e58190100a53420  /tmp/sculta-3d-0.4.6.tgz" | sha256sum -c - \
 && cd /opt/sculta && npm install --no-audit --no-fund --ignore-scripts /tmp/sculta-3d-0.4.6.tgz \
 && rm -f /tmp/sculta-3d-0.4.6.tgz && chmod -R a+rX /opt/sculta && rm -rf /root/.npm
ENV VS_SCULTA_BIN=/opt/sculta/node_modules/sculta-3d/bin/sculta.mjs
WORKDIR /app
COPY pyproject.toml uv.lock ./
# The asr extra (faster-whisper) powers upload transcription and word alignment; without it upload jobs fail.
RUN uv sync --frozen --no-dev --extra asr --no-install-project
# Kokoro TTS runs as a separate process from its own venv (GPL phonemizer chain stays out of video_studio).
# Models are pinned by checksum; selecting it is still opt-in via VS_TTS_PROVIDER=kokoro.
COPY services/kokoro_tts/pyproject.toml services/kokoro_tts/uv.lock /opt/kokoro/
RUN cd /opt/kokoro && UV_PROJECT_ENVIRONMENT=/opt/kokoro/.venv uv sync --frozen --no-dev \
 && mkdir -p /opt/kokoro/models \
 && python -c "import urllib.request as u; b='https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/'; [u.urlretrieve(b + n, '/opt/kokoro/models/' + n) for n in ('kokoro-v1.0.onnx', 'voices-v1.0.bin')]" \
 && echo "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5  /opt/kokoro/models/kokoro-v1.0.onnx" | sha256sum -c - \
 && echo "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d  /opt/kokoro/models/voices-v1.0.bin" | sha256sum -c -
COPY services/kokoro_tts/synth.py /opt/kokoro/
ENV VS_KOKORO_COMMAND="/opt/kokoro/.venv/bin/python /opt/kokoro/synth.py" \
    VS_KOKORO_MODEL=/opt/kokoro/models/kokoro-v1.0.onnx \
    VS_KOKORO_VOICES=/opt/kokoro/models/voices-v1.0.bin
# External caption fonts (e.g. 17 MB NotoSansCJKsc-Bold.otf) stay out of git and are fetched with
# SHA-256 verification into a cached build layer before copying application source files.
COPY src/video_studio/assets/fonts/manifest.json /tmp/fonts-manifest.json
COPY scripts/fetch_fonts.py /tmp/fetch_fonts.py
RUN python /tmp/fetch_fonts.py --manifest /tmp/fonts-manifest.json --dest /usr/share/fonts/aividio --external-only \
 && python /tmp/fetch_fonts.py --manifest /tmp/fonts-manifest.json --dest /usr/share/fonts/aividio --external-only --verify \
 && chmod -R a+rX /usr/share/fonts/aividio \
 && rm -f /tmp/fonts-manifest.json /tmp/fetch_fonts.py
ENV VS_FONTS_DIR=/usr/share/fonts/aividio
COPY . .
RUN python scripts/fetch_fonts.py --dest /usr/share/fonts/aividio --verify \
 && uv sync --frozen --no-dev --extra asr \
 && useradd --system --uid 10001 app \
 && mkdir -p /data && chown app /data
USER app
# The app user has no home directory; Whisper weights download once into the data volume.
ENV VS_DATA_DIR=/data HF_HOME=/data/models
EXPOSE 8080
CMD ["uvicorn", "video_studio.api:app", "--host", "0.0.0.0", "--port", "8080"]
