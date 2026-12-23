#!/bin/sh
# rlottie from Samsung/rlottie at a pinned commit, in place of the library inside the rlottie-python wheel.
# The wheel (1.3.8, August 2025, the newest on PyPI) is built from a fork that lacks the upstream fixes of 2026
# for heap and stack overflows and runaway nesting, and the files it reads come from strangers.
#
#   sh build_rlottie.sh            build and install into the installed rlottie_python package
#   sh build_rlottie.sh OUTDIR     build and leave librlottie.so and librlottie.commit in OUTDIR (Dockerfile)
#
# Needs git, cmake, make and g++. The commit id is checked after the fetch, so the source cannot be swapped.
set -eu
RLOTTIE_COMMIT=ea06d2f29ba01b8d06c00a838d107f5e484ae59b
out=${1:-$(python3 -I -c 'import importlib.util, os; print(os.path.dirname(importlib.util.find_spec("rlottie_python").origin))')}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
git -C "$work" init -q
git -C "$work" fetch -q --depth 1 https://github.com/Samsung/rlottie "$RLOTTIE_COMMIT"
git -C "$work" checkout -q FETCH_HEAD
test "$(git -C "$work" rev-parse HEAD)" = "$RLOTTIE_COMMIT"
# One upstream limit has to be raised: the "shape content budget" of 34465a9 (2026-08-06) charges every
# animated path 1024 of 15000, so after 14 of them the rest of the picture is silently not drawn: 144 of 322
# real Telegram animations rendered wrong, with characters missing. What it bounds (repeaters) is bounded
# here by the converter's memory, CPU and time limits. tests/test_sticker_sandbox.py renders such a picture.
budget=src/lottie/lottieitem.cpp
grep -qx 'static constexpr size_t kMaxShapeContentBudget = 15000;' "$work/$budget"
sed -i 's/^static constexpr size_t kMaxShapeContentBudget = 15000;$/static constexpr size_t kMaxShapeContentBudget = 4000000;/' "$work/$budget"
grep -qx 'static constexpr size_t kMaxShapeContentBudget = 4000000;' "$work/$budget"
# An upstream bug: an outline of more than 32767 points is skipped without telling the task's owner that it is
# done, and the caller then waits for itself forever (a 270 byte sticker with a dash of 0.01 holds a converter
# until its timeout). Finish the task as the normal end of the function does.
raster=src/vector/vraster.cpp
sed -i '/mPath.points().size() + mPath.segments() > SHRT_MAX) {$/{n;s/^\( *\)return;$/\1mPath = VPath();\n\1mRle.notify();\n\1return;/}' "$work/$raster"
test "$(grep -A3 'mPath.segments() > SHRT_MAX) {$' "$work/$raster" | grep -cE '^ *(mPath = VPath\(\);|mRle.notify\(\);|return;)$')" = 3
# no render threads and no model cache: one sticker per process. The image loader stays a separate module that
# is not installed, so no picture decoder is ever loaded (Telegram stickers have no pictures).
cmake -S "$work" -B "$work/build" -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=ON -DLOTTIE_THREAD=OFF -DLOTTIE_CACHE=OFF >/dev/null
cmake --build "$work/build" --target rlottie -- -j"$(nproc)" >/dev/null
mkdir -p "$out"
rm -f "$out"/librlottie.so.*     # further copies of the old library in the wheel
cp -L "$work/build/librlottie.so" "$out/librlottie.so"
echo "$RLOTTIE_COMMIT" > "$out/librlottie.commit"
