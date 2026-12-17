#!/bin/sh
exec sh "$(dirname "$0")/../../src/vitruvio/ingest/run_audio.sh" "$@"
