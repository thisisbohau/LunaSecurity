FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libgl1 libglib2.0-0 git \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# CPU-only PyTorch keeps the image ~2 GB smaller than the default CUDA build
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch torchvision \
 && pip install --no-cache-dir -r requirements.txt

COPY luna_vision ./luna_vision

ENV PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    LUNA_VISION_CONFIG=/config/config.yaml \
    LUNA_VISION_DATA=/data \
    YOLO_CONFIG_DIR=/data/ultralytics

EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if b'\"ok\"' in urllib.request.urlopen('http://127.0.0.1:8090/api/health',timeout=4).read() else 1)"

# model weights are downloaded once into /data/models and kept on the volume
CMD ["sh", "-c", "mkdir -p /data/models && cd /data/models && exec python -m luna_vision.main"]
