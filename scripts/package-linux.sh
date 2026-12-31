#!/usr/bin/env bash
# Combine the two native builds into one offline release.
set -euo pipefail
cd "$(dirname "$0")/.."
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
pkg="$stage/supersensor"
mkdir -p "$pkg/bin" dist
cp -r README.md VERSION Makefile install.py supersensor.py stress.py Dockerfile \
    test_amd.py test_install.py test_gpu_mapping.py test_dimms.py supersensor.gif third_party "$pkg/"
for arch in x86_64 aarch64; do
    helper="nvidia-gpu-sensors-linux-$arch"
    machine=$(LC_ALL=C readelf -h "native/$helper" | awk -F: '/Machine:/ {print $2}')
    case "$arch:$machine" in
        x86_64:*X86-64*|aarch64:*AArch64*) ;;
        *) echo "Wrong machine for $helper ($machine)" >&2; exit 1 ;;
    esac
    if readelf -l "native/$helper" | grep -q INTERP; then
        echo "Expected a static binary for $helper" >&2
        exit 1
    fi
    install -m 0755 "native/$helper" "$pkg/bin/"
    cp "native/musl-$arch.COPYRIGHT" "$pkg/bin/"
done
(cd "$pkg/bin" && sha256sum nvidia-gpu-sensors-linux-* > SHA256SUMS)
tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner \
    -C "$stage" -czf dist/supersensor-linux.tar.gz supersensor
(cd dist && sha256sum supersensor-linux.tar.gz > SHA256SUMS)

# Check the actual archive with all compiler access disabled.
mkdir "$stage/check"
tar -xzf dist/supersensor-linux.tar.gz -C "$stage/check"
cd "$stage/check/supersensor"
export CC=/no/compiler
python3 install.py --bindir "$stage/paired" --gpu-sensors yes
cmp "bin/nvidia-gpu-sensors-linux-$(uname -m)" "$stage/paired/nvidia-gpu-sensors"
"$stage/paired/nvidia-gpu-sensors" --help | grep -q -- '--mapping'
test "$("$stage/paired/supersensor" --version)" = "supersensor $(cat VERSION)"
python3 install.py --bindir "$stage/monitor" --gpu-sensors no
test ! -e "$stage/monitor/nvidia-gpu-sensors"
