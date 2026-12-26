# Build context contains only requirements.lock. The source is mounted read-only at test time.
FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git libgomp1 nodejs \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock /tmp/requirements.lock
RUN python3 -m pip install --index-url https://pypi.org/simple --no-cache-dir \
        --disable-pip-version-check -r /tmp/requirements.lock \
    && python3 -m pip check

# Keep the revision and SHA-256 in sync with install.sh and src/fingerprints.py.
ENV SCOUT_WORK=/opt/video-scout
RUN mkdir -p "$SCOUT_WORK" \
    && curl -fsSL --proto '=https' --retry 3 --max-time 240 \
        'https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/6b7c523703ae26e39be4b03774966f8571c7f523/onnx/vision_model_quantized.onnx' \
        -o "$SCOUT_WORK/clip.onnx" \
    && echo "583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299  $SCOUT_WORK/clip.onnx" | sha256sum -c -
