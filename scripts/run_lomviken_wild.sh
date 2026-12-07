#!/usr/bin/env bash
# "Wild" LOMVIKEN layouts: much more irregularity (entropy) while the outer border stays clean.
# Adds two paradigms next to the results of scripts/run_lomviken.sh (which it does not re-run):
#
#   wild     entropy weight 120 (3x the entropy paradigm), border notches 5x as expensive
#   wilder   entropy weight 250, border notches 5x as expensive
# Both count frame edges closer than 3 cm as aligned (--stagger-tol 3), so the search cannot buy
# "irregularity" with offsets of a few millimetres; the report measures entropy the same way.
#
# for every scenario (S1, S2, S3) at 180x120, 150x100 and 165x90 (the shape S1 prefers),
# 18 configurations in out/lomviken/<scenario>/<target>/<paradigm>/, then rebuilds
# out/report/Bilderwand-LOMVIKEN.pdf from everything below out/lomviken (section "Wild layouts").
# Gap uniformity is traded for irregularity; the report shows the most irregular layouts with a
# clean border (no notch, all four corners) and at most 3 cm gap deviation.
#
# Usage:  scripts/run_lomviken_wild.sh [TOTAL_MINUTES] [RUNS]
#   TOTAL_MINUTES  wall-clock budget for all 18 configurations (default 90, i.e. 5 min each)
#   RUNS           annealing runs per configuration (default 3 x cores)
# Environment: COLLAGE (command for the search, default "uv run collage"), NO_REPORT=1 (skip the report).
# If LaTeX is missing on the machine, the .tex is still written: cd out/report && latexmk -pdf Bilderwand-LOMVIKEN.tex
set -euo pipefail
cd "$(dirname "$0")/.."

TOTAL_MINUTES=${1:-90}
CORES=$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 4)
RUNS=${2:-$((3 * CORES))}
N_CONFIGS=18
MINUTES=$(python3 -c "print(round($TOTAL_MINUTES / $N_CONFIGS, 2))")
read -r -a COLLAGE <<< "${COLLAGE:-uv run collage}"
INV=Bilderwand-LOMVIKEN.toml
# same settings as scripts/run_lomviken.sh, plus the wild terms
COMMON=(--inventory "$INV" --runs "$RUNS" --minutes "$MINUTES" --layouts 4 --no-compile
        --gap-min 3 --gap-max 10 --frame-bonus 0 --frame-tiebreak none --reprint-cost 1 --min-frames 8
        --notch-weight 15 --stagger-tol 3)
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
  for T in 180x120 150x100 165x90; do
    run "$S/$T/wild"   --scenario "$S" --target "$T" --entropy 120
    run "$S/$T/wilder" --scenario "$S" --target "$T" --entropy 250
  done
done

if [[ "${NO_REPORT:-0}" != 1 ]]; then
  echo "=== report"
  uv run collage-scenarios out/lomviken --out out/report 2>&1 | grep --line-buffered -v '^run '
fi
echo "done $(date)"
