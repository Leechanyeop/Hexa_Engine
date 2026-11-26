# HEXAD 관제판 — 작은 컨테이너 하나 (메모리 256MB, CPU 0.5). 외부 CDN 없음.
FROM python:3.12-slim
RUN pip install --no-cache-dir pyyaml==6.0.2
WORKDIR /hub
COPY hub.py /hub/hub.py
USER 65534:65534
ENV PYTHONUNBUFFERED=1 HUB_BIND=127.0.0.1 HUB_PORT=18900 HUB_SCREENS=/hub/screens.yaml HUB_SNAPSHOT_DIR=/ro/hexad_snapshot HUB_DATA_ROOT=/ro
CMD ["python3", "/hub/hub.py"]
