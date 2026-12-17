#!/usr/bin/env bash
# Build the native static helper on a Debian/Ubuntu runner with musl-tools.
set -euo pipefail
cd "$(dirname "$0")/.."
arch=$(uname -m)
case "$arch" in x86_64|aarch64) ;; *) echo "Unsupported architecture $arch" >&2; exit 1 ;; esac
mkdir -p native
helper=native/nvidia-gpu-sensors-linux-$arch
musl-gcc -std=c11 -O2 -Wall -Wextra -static -s -o "$helper" \
    third_party/nvidia-gpu-sensors/nvidia-gpu-sensors.c
cp -L /usr/share/doc/musl/copyright "native/musl-$arch.COPYRIGHT"
file "$helper"
"$helper" --help | grep -q -- '--mapping'
