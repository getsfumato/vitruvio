# Spanish media retrieval pilot

Use this synthetic subset of #122 with the passage runtime from #146 (ed95efc or newer) and the isolated workers from #144 and #145. The generator requires macOS with the Spanish Mónica and Paulina voices and FFmpeg. Generated speech can vary by OS version. The scorer requires Python 3.11+, Vitruvio with the local-text extra, and the cached BAAI/bge-m3 revision 5617a9f61b028005a4858fdac845db406aefb181. Configure a dedicated local model folder and independent calibration clip per the audio worker instructions. Keep the input directory outside the repository.

Run the following from this directory after building the two local Docker images. Set PDF_WORKER and AUDIO_WORKER to the absolute paths to the respective run.sh scripts and PYTHON to the interpreter with the passage runtime. MODEL points at the local ASR directory.

```sh
set -eu
root=$(mktemp -d)/pilot
uv run --no-project --with reportlab==5.1.3 --with pillow==13.0.0 --with pypdfium2==4.30.0 generate.py "$root"
for f in "$root"/*.pdf; do sh "$PDF_WORKER" "$f" "$f.jsonl"; done
for f in "$root"/*.mp3; do
  sh "$AUDIO_WORKER" "$f" "$f.jsonl" "$MODEL" Systran/faster-whisper-base ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66
done
HF_HUB_OFFLINE=1 OMP_NUM_THREADS=4 "$PYTHON" score.py "$root"
```

The generator writes 20 two-page documents (digital, mixed and scanned) and two 150-second recordings. Each voice speaks ten independent sentences separated by silence. The gold file records the source, target page or spoken interval and reference text before extraction. Each group has 20 queries. Spanish probes are single topic words. English probes are questions about the Spanish documents. The scorer checks original digest and exact page or overlapping audio fragment of at most 15 seconds. It includes flagged pages for this synthetic test only. It measures the first relevant rank through ten hits and nearest-rank wall-clock latency including query embedding. Auto lets the planner choose operators. Semantic requires vector use and may also use lexical evidence.

## Local CPU baseline

The full aggregate output is in baseline.jsonl. Results on this small, deliberately simple set do not predict real lecture quality.

| Mode | PDF ES R@1 | PDF EN R@1 | Audio ES R@1 |
| --- | ---: | ---: | ---: |
| Lexical | 20/20 | 0/20 | 18/20 |
| Semantic | 20/20 | 20/20 | 20/20 |
| Auto | 20/20 | 0/20 | 18/20 |

Auto selected no vectors. Use explicit semantic mode for cross-language queries pending planner evaluation. The base ASR model produced eight word edits over 125 reference words (6.4% WER, above 5%). Test turbo and dense speech separately before accepting a model. The WER normalization ignores punctuation and case and preserves accents. This pilot covers neither image evaluation nor entity/relation metrics.
