FROM python:3.12-slim-bookworm
ARG OCR_PACKAGES=""
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr $OCR_PACKAGES \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir pypdfium2==4.30.0 Pillow==11.3.0
COPY pages.py /pages.py
USER 65534:65534
ENTRYPOINT ["timeout", "-k", "10", "3600", "python", "-I", "-u", "/pages.py"]
