# Spanish PDF extraction

Run from this directory with Docker. Input should be an admitted local snapshot. No original or output path is mounted into the container. Dependencies are fetched only during build.

```sh
docker build -t vitruvio-pdf:local .
uv run --no-project --with reportlab==5.1.3 --with pillow==13.0.0 --with pypdfium2==4.30.0 check.py
./run.sh original.pdf pages.jsonl --max-pages 2048 --max-bytes 209715200
```

Each JSON line carries page order, a full-page region in PDF points, extractor versions and text. Keep this derivative linked to the immutable original. Native coverage below 20 alphanumeric characters triggers rasterization at up to 300 DPI and 16 megapixels. OCR, suspiciously short and empty pages require review. The synthetic scan lost a diaeresis in testing. The worker does not reconstruct tables or certify reading order within the page. Docling is unevaluated.

The worker has no network, a read-only root filesystem, bounded scratch space, CPU, memory, process count and a wall timeout. Existing outputs are never overwritten. Standard error reports separate peak RSS values for the Python worker and its largest child in KiB. These are not a simultaneous process-tree measurement.
