#!/usr/bin/env bash
# SPDX-License-Identifier: LGPL-2.1-or-later
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
root=$PWD
build=$root/.build
upstream=$build/libfprint
revision=a7f5a43826462b1043c8b3704e11e17d031b0ee6
upstream_url=https://github.com/Zeanon/libfprint.git

if [[ $# != 0 && ( $# != 1 || $1 != --probe-only ) ]]; then
  echo "Usage: $0 [--probe-only]" >&2
  exit 2
fi

mkdir -p "$build/bin"
cc -std=c17 -O2 -Wall -Wextra -Werror src/bf5131-probe.c \
  $(pkg-config --cflags --libs libusb-1.0) -o "$build/bin/bf5131-probe"

if [[ ${1:-} == --probe-only ]]; then
  exit 0
fi

if [[ ! -x .venv/bin/python ]]; then
  python3 -m venv .venv
fi
.venv/bin/python -m pip install --disable-pip-version-check -r requirements-build.txt
export PATH="$root/.venv/bin:$PATH"

if [[ ! -e $upstream/.git ]]; then
  git init -q "$upstream"
fi
if ! git -C "$upstream" cat-file -e "$revision^{commit}" 2>/dev/null; then
  git -C "$upstream" fetch --depth=1 "$upstream_url" "$revision"
fi
if [[ $(git -C "$upstream" rev-parse HEAD 2>/dev/null || true) != "$revision" ]]; then
  git -C "$upstream" switch --detach "$revision"
fi

if ! git -C "$upstream" apply --reverse --check "$root/patches/libfprint.patch" 2>/dev/null; then
  git -C "$upstream" apply --check "$root/patches/libfprint.patch"
  git -C "$upstream" apply "$root/patches/libfprint.patch"
fi
cp -- src/bf5131.c src/bf5131_vendor.c "$upstream/libfprint/drivers/"

build_libfprint() {
  local name=$1 driver=$2 target=$build/$1
  if [[ ! -f $target/build.ninja ]]; then
    meson setup "$target" "$upstream" -Ddrivers="$driver" -Dintrospection=false \
      -Dudev_rules=disabled -Dudev_hwdb=disabled
  fi
  meson compile -C "$target"
  cc -std=c17 -O2 -Wall -Wextra -Werror \
    -I"$upstream/libfprint" -I"$target/libfprint" src/bf5131-check.c \
    -L"$target/libfprint" "-Wl,-rpath,\$ORIGIN/../$name/libfprint" \
    -lfprint-2 $(pkg-config --cflags --libs gio-2.0) -o "$build/bin/check-$name"
}

build_libfprint image bf5131
build_libfprint vendor bf5131_vendor

cc -std=c17 -O2 -Wall -Wextra -Werror -DBF5131_IMAGE_CHECK \
  -I"$upstream/libfprint" -I"$build/image/libfprint" src/bf5131-probe.c src/bf5131-image.c \
  -L"$build/image/libfprint" '-Wl,-rpath,$ORIGIN/../image/libfprint' \
  -lfprint-2 -lm $(pkg-config --cflags --libs libusb-1.0 gio-2.0) \
  -o "$build/bin/bf5131-image-check"
