#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Build the recovery archive tool with the existing OpenWrt ARM toolchain.
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
openwrt=${OWRT_WORK:-/tmp/cudy-wr3600-port/openwrt-25.12.6}
source="$openwrt/dl/tar-1.35.tar.gz"
toolchains=("$openwrt"/staging_dir/toolchain-arm_cortex-a7+neon-vfpv4_*_musl_eabi)
toolchain=${toolchains[0]}
test -x "$toolchain/bin/arm-openwrt-linux-muslgnueabi-gcc"
# SHA-256 from the GNU tar 1.35 release announcement, for the gzip archive.
checksum=14d55e32063ea9526e057fbf35fcabd53378e769787eff7919c3755b02d2b57e
printf '%s  %s\n' "$checksum" "$source" | sha256sum -c

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
tar -xf "$source" -C "$work"
cd "$work/tar-1.35"
export STAGING_DIR="$openwrt/staging_dir"
prefix="$toolchain/bin/arm-openwrt-linux-muslgnueabi"
CC="$prefix-gcc" LDFLAGS=-static FORCE_UNSAFE_CONFIGURE=1 \
    ./configure --host=arm-openwrt-linux-muslgnueabi --without-selinux --without-posix-acls --disable-nls \
    > "$work/configure.log" 2>&1 || { cat "$work/configure.log" >&2; exit 1; }
grep -Eq '^#define HAVE_(SYS|ATTR)_XATTR_H 1' config.h ||
    { echo 'The toolchain did not enable xattr support in GNU tar.' >&2; exit 1; }
make -j"${JOBS:-4}" > "$work/build.log" 2>&1 || { tail -n 80 "$work/build.log" >&2; exit 1; }
"$prefix-strip" src/tar
output="$repo/.work/router-tools"
mkdir -p "$output"
install -m 755 src/tar "$output/tar-arm"
printf 'Built %s/tar-arm\n' "$output"
