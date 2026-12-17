FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir faster-whisper==1.2.1 numpy==2.2.6
COPY --chmod=0444 audio.py /audio.py
ENV HF_HUB_OFFLINE=1 OMP_NUM_THREADS=2
USER 65534:65534
ENTRYPOINT ["timeout","-k","10","28800","python","-I","-u","/audio.py"]
