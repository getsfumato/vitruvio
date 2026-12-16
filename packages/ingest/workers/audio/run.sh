#!/bin/sh
# run.sh INPUT OUTPUT_JSONL LOCAL_MODEL_DIRECTORY MODEL_NAME REVISION [limits]
set -eu
umask 077
input=$1
output=$2
model=$3
name=$4
revision=$5
shift 5
test -f "$input" && test ! -L "$input" || exit 2
test -d "$model" && test -f "$model/model.bin" || exit 2
test ! -e "$output" && test ! -L "$output" || exit 2
temporary=$(mktemp "$output.XXXXXX")
trap 'rm -f "$temporary"' EXIT
trap 'exit 1' INT TERM HUP
docker run --rm -i --pull=never --network=none --read-only --cap-drop=ALL \
    --security-opt=no-new-privileges --memory=8g --memory-swap=8g --cpus=2 \
    --pids-limit=96 --tmpfs /tmp:rw,noexec,nosuid,size=600m,mode=1777 \
    --mount "type=bind,src=$model,dst=/model,readonly" --ulimit cpu=54000 \
    vitruvio-asr:local "$name" "$revision" "$@" < "$input" > "$temporary"
ln "$temporary" "$output"
