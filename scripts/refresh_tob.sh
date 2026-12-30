#!/usr/bin/env bash
# Rebuild docs/data/tob from the noaa-pha reconstruction, for one GHCN-M vintage.
#
#   usage: scripts/refresh_tob.sh <YYYYMMDD> [jobs]
#
# The vintage must be the one that docs/data/qcu and docs/data/qcf hold, because
# the TOB adjustment of a station depends on the station's long-term means.
#
# This runs only on the machine that holds the vintage pipeline:
#
#   ~/noaa-archive/                 one tarball for each vintage (cron fetch)
#   ~/vintages/v<YYYYMMDD>/         the vintage solved with no hints
#   ~/vintages/hints/<YYYYMMDD>/    the hint store, one directory for each vintage
#   $NOAA_PHA_REPO                  the noaa-pha checkout (default: ../noaa-pha)
#
# Steps:
#   1. Solve the vintage with no hints, if the store does not hold it
#      (~/vintages/scripts/solve.sh). The store must stay independent.
#   2. Solve it again in a separate base with every OTHER vintage as a hint,
#      and run TOBMain there. That base is <noaa-pha>/data-v<YYYYMMDD>-tob.
#   3. Export the CSVs with scripts/generate_tob.py.
#
# Step 1 takes about 10 minutes and step 2 about 30. Run the script through qex.
set -eu
V=${1:?usage: refresh_tob.sh <YYYYMMDD> [jobs]}
JOBS=${2:-8}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
REPO=$(cd "${NOAA_PHA_REPO:-$HERE/../noaa-pha}" && pwd)
VROOT=$HOME/vintages
STORE=$VROOT/hints
REF=$VROOT/v$V
B=$REPO/data-v$V-tob
log() { echo "$(date +%F\ %T) $*"; }

if [ ! -d "$STORE/$V" ] || [ ! -d "$REF/intermediate/tob_basis" ]; then
  log "solving $V with no hints"
  "$VROOT/scripts/solve.sh" --repo "$REPO" --jobs "$JOBS" "$HOME/noaa-archive" "$V"
fi
[ -d "$REF/intermediate/tob_basis" ] || { echo "no solved base at $REF" >&2; exit 1; }

if [ ! -d "$B/input" ]; then
  log "building $B from $REF"
  mkdir -p "$B/intermediate" "$B/output"
  cp -r "$REF/input" "$B/input"
  cp -r "$REF/output/qcf" "$B/output/qcf"
  cp -r "$REF/intermediate/tob_basis" "$B/intermediate/tob_basis"
  cp "$REF/mshr_enhanced.txt.zip" "$REF/phr.txt.zip" "$B/"
  sed "s|$REF/|$B/|g" "$REF/tob.properties" > "$B/tob.properties"
fi

# Every vintage of the store is a donor, except the one that is solved here.
args=()
for d in "$STORE"/*/; do
  d=${d%/}
  [ "$(basename "$d")" = "$V" ] || args+=(--hints "$d")
done
log "hinted solve of $V with $(( ${#args[@]} / 2 )) hint sets, jobs=$JOBS"
cd "$REPO"
uv run python src/python/reconstruct_his.py --base "$B" --jobs "$JOBS" "${args[@]}" > "$B/solve.log" 2>&1
log "solve done: $(ls "$B/intermediate/history" | wc -l) histories"
bin/TOBMain -p "$B/tob.properties" > "$B/tobmain.out" 2>&1
log "TOB done: $(ls "$B/intermediate/tob/tavg" | wc -l) stations"

cd "$HERE"
python3 scripts/generate_tob.py --base "$B"
