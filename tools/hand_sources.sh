#!/usr/bin/env bash
# Prepare the same translation units and headers for scoring and driver checks.
set -euo pipefail
mkdir -p "$1"/{sources,original}
cd "$1"
fetch() {
    local repo=$1 rev=$2 digest=$3 name=${1##*/}
    local archive="sources/$name-$rev.tar.gz"
    echo "Preparing $name at ${SECONDS}s"
    if [[ ! -f $archive ]]; then
        curl -fSL --retry 2 --max-time 60 --remove-on-error \
            "https://codeload.github.com/$repo/tar.gz/$rev" -o "$archive"
    fi
    echo "$digest  $archive" | sha256sum -c -
    mkdir -p "sources/$name"
    tar -xzf "$archive" -C "sources/$name" --strip-components=1
}
fetch DaveGamble/cJSON 6d9f2443ab071f86e5d9b43025a40929ec41c46c \
    2ee53560eb76b6d84d96989689ff46ccc4cd1a9c786967486b3105a7087d1756
fetch benhoyt/inih 523093ea012a3591550a676f9d811557a1243ee0 \
    6d0ba0ff0e4e2c466fdb9147749cc8e03c773fe74283f3936eafdb9d22da2e37
fetch lvandeve/lodepng 0578571cf6c37ac59df9a8a3796d7bdb4eeeaa0e \
    cb1025df75d9931072144c9c83cb667519d1a45f4aaa54ef562cf4e9d8a46fcb
fetch madler/zlib 3a4e51569cbdf19726935cd308e69d395d051935 \
    26e00dca289fe8faaf881c2103e28bd522b544e5de4f57c998ced27876d76c23
cd sources
cp cJSON/cJSON.{c,h} inih/ini.{c,h} lodepng/lodepng.h zlib/{examples/zpipe.c,zlib.h,zconf.h} ../original/
cp lodepng/lodepng.cpp ../original/lodepng.c
