#!/usr/bin/env bash
# Compare the original and reduced libraries with their upstream C drivers.
set -euo pipefail
mkdir -p "${1:-out/hand}"
cd "${1:-out/hand}"
root=$PWD
fetch() {
    local name=${1##*/}
    if [[ ! -e $name ]]; then
        git init -q "$name"
        git -C "$name" fetch -q --depth=1 "https://github.com/$1.git" "$2"
        git -C "$name" checkout -q --detach FETCH_HEAD
    fi
    [[ $(git -C "$name" rev-parse HEAD) == "$2" ]] || { echo "Wrong revision for $name" >&2; exit 1; }
    git -C "$name" diff --quiet HEAD --
}
fetch DaveGamble/cJSON 6d9f2443ab071f86e5d9b43025a40929ec41c46c
fetch benhoyt/inih 523093ea012a3591550a676f9d811557a1243ee0
fetch lvandeve/lodepng 0578571cf6c37ac59df9a8a3796d7bdb4eeeaa0e
fetch madler/zlib 3a4e51569cbdf19726935cd308e69d395d051935
mkdir -p original reduced
cp cJSON/cJSON.c inih/ini.c zlib/examples/zpipe.c original/
cp lodepng/lodepng.cpp original/lodepng.c
includes=(-I cJSON -I inih -I lodepng)
wayward-eagle reduce original/*.c "${includes[@]}" --out-dir reduced -j 4
for arm in original reduced; do
    echo "Checking $arm at ${SECONDS}s"
    cc=(gcc -std=c99 -O1 "${includes[@]}")
    "${cc[@]}" "$arm/cJSON.c" cJSON/test.c -lm -o "$arm/json"
    timeout 15 "$arm/json" > "$arm/json.txt"
    "${cc[@]}" "$arm/ini.c" inih/tests/unittest.c -o "$arm/ini"
    (cd inih/tests && timeout 15 "$root/$arm/ini") > "$arm/ini.txt"
    cmp inih/tests/baseline_multi.txt "$arm/ini.txt"
    "${cc[@]}" "$arm/lodepng.c" lodepng/examples/example_encode.c -lm -o "$arm/encode"
    timeout 15 "$arm/encode" "$arm/image.png"
    "${cc[@]}" "$arm/zpipe.c" -lz -o "$arm/pipe"
    timeout 15 "$arm/pipe" < cJSON/cJSON.c > "$arm/json.z"
    timeout 15 "$arm/pipe" -d < "$arm/json.z" > "$arm/raw"
    cmp cJSON/cJSON.c "$arm/raw"
done
for file in json.txt image.png json.z; do
    cmp "original/$file" "reduced/$file"
done
echo "4/4 matched in ${SECONDS}s"
