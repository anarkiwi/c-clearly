#!/usr/bin/env bash
# Compare the original and reduced libraries with their upstream C drivers.
set -euo pipefail
tools=$(realpath "$(dirname "$0")")
"$tools/hand_sources.sh" "${1:-out/hand}"
cd "${1:-out/hand}"
root=$PWD
mkdir -p reduced
includes=(-I original)
wayward-eagle reduce original/*.c "${includes[@]}" --out-dir reduced -j 4
for arm in original reduced; do
    echo "Checking $arm at ${SECONDS}s"
    cc=(gcc -std=c99 -O1 "${includes[@]}")
    "${cc[@]}" "$arm/cJSON.c" sources/cJSON/test.c -lm -o "$arm/json"
    timeout 15 "$arm/json" > "$arm/json.txt"
    "${cc[@]}" "$arm/ini.c" sources/inih/tests/unittest.c -o "$arm/ini"
    (cd sources/inih/tests && timeout 15 "$root/$arm/ini") > "$arm/ini.txt"
    cmp sources/inih/tests/baseline_multi.txt "$arm/ini.txt"
    "${cc[@]}" "$arm/lodepng.c" sources/lodepng/examples/example_encode.c -lm -o "$arm/encode"
    timeout 15 "$arm/encode" "$arm/image.png"
    "${cc[@]}" -iquote "$arm" "$tools/scanlines.c" -lm -o "$arm/scanlines"
    timeout 15 "$arm/scanlines" > "$arm/scanlines.bin"
    "${cc[@]}" "$arm/zpipe.c" -lz -o "$arm/pipe"
    timeout 15 "$arm/pipe" < original/cJSON.c > "$arm/json.z"
    timeout 15 "$arm/pipe" -d < "$arm/json.z" > "$arm/raw"
    cmp original/cJSON.c "$arm/raw"
done
for file in json.txt image.png scanlines.bin json.z; do
    cmp "original/$file" "reduced/$file"
done
echo "4/4 matched in ${SECONDS}s"
