# Local audio extraction

See the [CLI audio setup](../../../../docs/brain/ingest.mdx#local-audio-transcription) to enable automatic transcription in `vitruvio ingest`. The steps below run the standalone worker.

Use a multilingual model for automatic language detection or pass --language with a supported model code. The final JSON record includes the segment count and checksum.
Run the boundary checks from the repository root with `python -m packages.ingest.workers.audio.test_audio_windows`. Build and run from this directory. The model must be a local CTranslate2 directory containing real files. Copy symlinked snapshot files with dereferencing into a dedicated model directory before mounting. Only that directory is mounted read-only.

For optional calibration with `--max-wer 0.05`, provide two calibration files alongside the weights. Use an authorized clip of up to 30 seconds, separate from the input, and a matching UTF-8 reference.txt. The worker checks case-insensitive word error rate without punctuation, preserving accents. A result above 5% fails before transcribing the source. That short check detects regressions and does not establish corpus-level quality.

```sh
docker build -t vitruvio-asr:local .
ffmpeg -v error -i calibration.wav -ar 16000 -ac 1 -f s16le "$MODEL/reference.pcm"
./run.sh input.mp3 transcript.jsonl "$MODEL" "$MODEL_ID" "$REVISION"
python webvtt.py < transcript.jsonl > transcript.vtt
```

Use an admitted local snapshot. Input bytes are streamed to private scratch in an offline, non-root container. Defaults are 500 MiB and 14,400 seconds. Lower these with `--max-seconds` and `--max-bytes`. FFprobe checks audio presence and duration. Decoding is mono 16 kHz with a second duration check. The first JSON line declares the caller-supplied model ID and revision, CPU float32 and calibration results. Other lines carry window-relative recognition converted to absolute seconds, confidence and a media locator. Failed runs do not publish partial JSONL.

For a sparse stress fixture, record an independent synthetic sentence and pad it with silence to 300 seconds. Repeat it 1, 6 and 12 times for 5, 30 and 60 minute runs.

```sh
ffmpeg -v error -i sample.wav -af apad=whole_dur=300 -ar 16000 -ac 1 loop.wav
ffmpeg -v error -stream_loop 11 -i loop.wav -b:a 32k hour.mp3
```

Peak RSS values on stderr describe the worker and child process high-water marks separately. Child RSS can include inherited pages. These figures do not measure simultaneous tree RSS or isolate FFmpeg. The local base model is a smoke-test candidate. Dense speech, the turbo model, an annotated corpus and integration with source registration remain separate validation steps.
