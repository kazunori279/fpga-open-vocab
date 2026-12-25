#!/usr/bin/env bash
# Synthesize and place-and-route rtl/neon/ bitstreams with Efinity in Docker.
#
#   TOP_PARAMS="RQ=1,KPACK=1" ./build.sh gemm_top
#   TOP_PARAMS="RQ=1,KPACK=1" ./build.sh gemm_top_wide
set -euo pipefail

cd "$(dirname "$0")"
NEON_DIR="$PWD"
RTL_DIR="$(cd .. && pwd)"

TOP="${1:-gemm_top}"
case "$TOP" in
  gemm_top|gemm_top_wide) ;;
  *) echo "$0: unsupported top '$TOP' (expected gemm_top or gemm_top_wide)" >&2; exit 2 ;;
esac

for f in "$NEON_DIR/$TOP.v" "$RTL_DIR/${TOP}_io.isf" "$RTL_DIR/${TOP}.sdc" "$RTL_DIR/mk_peri.py"; do
  [ -f "$f" ] || { echo "$0: $f not found" >&2; exit 2; }
done

DEVICE=T8F49
TIMING=C2
WORK="/tmp/forgix-efinity-neon/${TOP}"

: "${EFINITY_VERSION:=2026.1}"
IMAGE="efinity-local:${EFINITY_VERSION}"
: "${PNR_OPTS:=}"
: "${TOP_PARAMS:=RQ=1,KPACK=1}"
: "${TAG:=}"

if [ -z "$(docker image ls -q "$IMAGE" 2>/dev/null)" ]; then
  echo "$0: Docker image $IMAGE not found" >&2
  exit 1
fi

echo "==> staging $TOP in $WORK"
rm -rf "$WORK" && mkdir -p "$WORK"

SOURCES=(gemm_link.v gemm_tile.v im2col_feed.v "$TOP.v")
cp "$RTL_DIR/${TOP}_io.isf" "$RTL_DIR/${TOP}.sdc" "$RTL_DIR/mk_peri.py" "$WORK/"
for s in "${SOURCES[@]}"; do
  cp "$NEON_DIR/$s" "$WORK/"
done

echo "==> interface: ${TOP}_io.isf -> ${TOP}.peri.xml"
docker run --rm --platform linux/amd64 -v "$WORK":/work -w /work "$IMAGE" \
  python3 mk_peri.py "$TOP" "$DEVICE"

if [ -n "$TOP_PARAMS" ]; then
  echo "==> top params on staged $TOP.v"
  IFS=',' read -ra _kv <<< "$TOP_PARAMS"
  for kv in "${_kv[@]}"; do
    k="${kv%%=*}"; v="${kv#*=}"
    grep -qE "^ *parameter integer +$k +=" "$WORK/$TOP.v" \
      || { echo "$0: no 'parameter integer $k' in $TOP.v" >&2; exit 2; }
    sed -E "s/^( *parameter integer +$k +=[[:space:]]*)[0-9]+/\1$v/" \
      "$WORK/$TOP.v" > "$WORK/.$TOP.v.tmp"
    cat "$WORK/.$TOP.v.tmp" > "$WORK/$TOP.v"
    rm -f "$WORK/.$TOP.v.tmp"
    grep -E "^ *parameter integer +$k +=" "$WORK/$TOP.v" | sed 's/^/      /'
  done
fi

echo "==> compile: map -> interface -> pnr -> bitstream (pnr: ${PNR_OPTS:-default}, params: ${TOP_PARAMS:-default})"
docker run --rm --platform linux/amd64 -v "$WORK":/work -w /work "$IMAGE" \
  efx_run.py "$TOP" --family Trion -d "$DEVICE" --timing_model "$TIMING" \
    -f compile --work_dir . -v "${SOURCES[@]}" \
    ${PNR_OPTS:+--pnr_opts $PNR_OPTS} \
    --pgm_opts mode=passive width=1 generate_header=off timestamp=off

OUTDIR="$NEON_DIR/bitstreams"
mkdir -p "$OUTDIR"
cp "$WORK/outflow/${TOP}.hex" "$OUTDIR/${TOP}${TAG}.hex"
for r in timing pinout res place; do
  for f in "$WORK/outflow/${TOP}."*"${r}"*; do
    [ -e "$f" ] || continue
    cp "$f" "$OUTDIR/${TOP}${TAG}.${f#"$WORK/outflow/${TOP}."}"
  done
done

echo "==> done: rtl/neon/bitstreams/${TOP}${TAG}.hex"
ls -l "$OUTDIR/${TOP}${TAG}.hex"
echo
sed -n '/Maximum possible analyzed clocks frequency/,/^$/p' "$OUTDIR/${TOP}${TAG}.timing.rpt"
