#!/usr/bin/env bash
# SPDX-License-Identifier: LGPL-2.1-or-later
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
build=$PWD/.build/windows
driver_url=https://catalog.s.download.windowsupdate.com/d/msdownload/update/driver/drvs/2019/03/95fb6921-f197-4806-b4a9-13378c7f42bf_308588cc2ade27286c75fa788bbdbde1e6ec5e64.cab
driver_sha256=ed82cc7abfb424936c23e47755660db29022f6e62c572f33912498d79ca80cdb
mkdir -p "$build"

if [[ ! -f $build/driver.cab ]]; then
  curl --fail --location --retry 2 --output "$build/driver.cab.part" "$driver_url"
  printf '%s  %s\n' "$driver_sha256" "$build/driver.cab.part" | sha256sum --check
  mv -- "$build/driver.cab.part" "$build/driver.cab"
fi
printf '%s  %s\n' "$driver_sha256" "$build/driver.cab" | sha256sum --check
bsdtar -xf "$build/driver.cab" -C "$build" SYNOEngineAdapter.dll byd_5131.dll

printf '%s\n' 'LIBRARY KERNEL32.dll' 'EXPORTS' GetStdHandle LoadLibraryA \
  GetProcAddress ReadFile WriteFile ExitProcess > "$build/kernel32.def"
llvm-dlltool -m i386:x86-64 -d "$build/kernel32.def" -l "$build/kernel32.lib"
clang --target=x86_64-pc-windows-msvc -O2 -Wall -Wextra -Werror \
  -ffreestanding -fno-stack-protector -c src/bf5131-vendor-worker.c \
  -o "$build/bf5131-vendor-worker.obj"
lld-link /subsystem:console /entry:start /nodefaultlib \
  "/out:$build/bf5131-vendor-worker.exe" "$build/bf5131-vendor-worker.obj" "$build/kernel32.lib"
