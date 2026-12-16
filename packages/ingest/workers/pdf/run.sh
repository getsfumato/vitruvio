#!/bin/sh
# Usage: run.sh original.pdf output.jsonl [--max-pages N] [--max-bytes N]
set -eu
umask 077
input=$1
output=$2
shift 2
test -f "$input" && test ! -L "$input" || exit 2
test ! -e "$output" && test ! -L "$output" || exit 2
temporary=$(mktemp "$output.XXXXXX")
trap 'rm -f "$temporary"' EXIT
trap 'exit 1' INT TERM HUP
docker run --rm -i --pull=never --network=none --read-only --cap-drop=ALL \
    --security-opt=no-new-privileges --memory=4g --memory-swap=4g --cpus=2 \
    --pids-limit=64 --tmpfs /tmp:rw,noexec,nosuid,size=512m,mode=1777 \
    --ulimit cpu=1800 --env OMP_THREAD_LIMIT=1 vitruvio-pdf:local "$@" < "$input" > "$temporary"
ln "$temporary" "$output"
