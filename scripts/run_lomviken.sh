#!/usr/bin/env bash
# Alternative wall with IKEA LOMVIKEN frames (inventory: Bilderwand-LOMVIKEN.toml).
# Runs every scenario x target size x paradigm into out/lomviken/<scenario>/<target>/<paradigm>/,
# then writes the combined document out/report/Bilderwand-LOMVIKEN.pdf (collage-scenarios).
# The results of the existing frames (out/<paradigm>/, Bilderwand.xlsx) are not touched.
#
#   scenarios   S1 = 12 existing photos, S2 = S1 + up to 5 squares reprinted as 32x32,
#               S3 = S1 + up to 9 of the 13x18 reprinted as 21x30 landscape
#   targets     180x120 and 150x100 with all 9 paradigms; 135x90, 165x110, 165x90 and 180x100 with
#               the baseline only (which target sizes work?)
#   frames-N    S1 with exactly N = 8..12 frames (what do 8-12 frames look like?)
#
# Compared with the existing-frames search: no bonus per frame and no "more frames is better"
# tie-break, at least 8 frames, nominal gap 3-10 cm, the fixed-gap paradigm uses 5 cm, and every
# reprinted photo costs a little so a reprint is only used where it improves the layout.
#
# Usage:  scripts/run_lomviken.sh [TOTAL_MINUTES] [RUNS]
#   TOTAL_MINUTES  wall-clock budget for all 71 configurations (default 75, i.e. ~1 min each)
#   RUNS           annealing runs per configuration (default 3 x cores)
# Environment: COLLAGE (command for the search, default "uv run collage"),
#              NO_REPORT=1 (skip the final report).
set -euo pipefail
cd "$(dirname "$0")/.."

TOTAL_MINUTES=${1:-75}
CORES=$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 4)
RUNS=${2:-$((3 * CORES))}
N_CONFIGS=71
MINUTES=$(python3 -c "print(round($TOTAL_MINUTES / $N_CONFIGS, 2))")
read -r -a COLLAGE <<< "${COLLAGE:-uv run collage}"
INV=Bilderwand-LOMVIKEN.toml
COMMON=(--inventory "$INV" --runs "$RUNS" --minutes "$MINUTES" --layouts 4 --no-compile
        --gap-min 3 --gap-max 10 --frame-bonus 0 --frame-tiebreak none --reprint-cost 1 --min-frames 8)
echo "budget $TOTAL_MINUTES min total, $MINUTES min per configuration, $RUNS runs each on $CORES cores"

run() {
  local dir=$1 log; shift
  echo "=== $dir  ($(date +%H:%M:%S))"
  log=$(mktemp)
  # only the best layout of a run is shown; a failed search shows the end of its log and stops the script
  if ! "${COLLAGE[@]}" "${COMMON[@]}" --out "out/lomviken/$dir" "$@" >"$log" 2>&1; then
    tail -n 25 "$log" >&2
    rm -f "$log"
    echo "FAILED: $dir" >&2
    exit 1
  fi
  grep -E '^ ?1 ' "$log" || true
  rm -f "$log"
}

for S in S1 S2 S3; do
  for T in 180x120 150x100; do
    D=$S/$T
    run "$D/free-gap"      --scenario "$S" --target "$T"
    run "$D/per-run-gap"   --scenario "$S" --target "$T" --gap-mode per-run
    run "$D/proportional"  --scenario "$S" --target "$T" --slack-rule proportional
    run "$D/gap-5"         --scenario "$S" --target "$T" --gap 5
    run "$D/linear-cost"   --scenario "$S" --target "$T" --cost-shape linear
    run "$D/free-gap-s1"   --scenario "$S" --target "$T" --seed 1
    run "$D/large-apart"   --scenario "$S" --target "$T" --large-count 2-3 --large-apart
    run "$D/entropy"       --scenario "$S" --target "$T" --entropy 40
    run "$D/large-entropy" --scenario "$S" --target "$T" --large-count 2-3 --large-apart --entropy 40
  done
  for T in 135x90 165x110 165x90 180x100; do
    run "$S/$T/free-gap" --scenario "$S" --target "$T"
  done
done
for N in 8 9 10 11 12; do
  run "S1/frames-$N/free-gap" --scenario S1 --target 160x105 --tol 20 --min-frames "$N" --max-frames "$N"
done

if [[ "${NO_REPORT:-0}" != 1 ]]; then
  echo "=== report"
  uv run collage-scenarios out/lomviken --out out/report 2>&1 | grep --line-buffered -v '^run '
fi
echo "done $(date)"
