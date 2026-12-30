#!/usr/bin/env python3
"""Export per-station TOB adjustment CSVs for the adjustment chart.

NOAA publishes neither the station histories nor the time-of-observation (TOB)
stage of GHCN-M, so the TOB series comes from the noaa-pha reconstruction:
histories recovered from the QCU/QCF residuals, then a TOBMain run over them.

The TOB adjustment of a station depends on the station's long-term monthly
means, so the values move a little each time NOAA adds data.  The CSVs must
therefore be exported from a base that was solved on the SAME GHCN-M vintage
that docs/data/qcu and docs/data/qcf hold.

Input: a noaa-pha base directory on which reconstruct_his.py and TOBMain ran:

    <base>/intermediate/history/<id>.his      observation-time timeline
    <base>/input/raw/tavg/<id>.raw.tavg       TOBMain input
    <base>/intermediate/tob/tavg/<id>.tob.tavg  TOBMain output
    <base>/intermediate/tob_basis/<id>/*.json   solver offsets, for gaps only

Output: docs/data/tob/<id>.csv, one row for each observation-time regime:

    YYYY-MM-DD,CODE,Jan,...,Dec       signed integers, 0.01 degC, tob - raw

The 12 values of a regime are the most frequent (tob - raw) of each calendar
month over the months that lie completely inside the regime.  TOBMain rounds
after it subtracts, so the offset of one (code, month) can differ by 0.01 degC
from year to year; one row cannot carry that, and --check counts what is left.

The chart plots a month only when QCU and QCF both hold it.  A regime that
touches no such month changes nothing on the chart, so it is left out and its
neighbours are merged when they carry the same observation time.

A station whose timeline has no adjustment gets no file (the chart reads a
missing file as "24HR, no adjustment").  Files of stations that no longer have
a TOB adjustment are deleted.

Usage:
    uv run scripts/generate_tob.py --base ../noaa-pha/data-vYYYYMMDD-hNNN
"""

from __future__ import annotations

import argparse
import calendar
import json
import math
import sys
from collections import Counter
from pathlib import Path

MISSING = -9999
ZERO_LABELS = {'24HR', '00HR'}


def read_station_values(path: Path) -> dict[tuple[int, int], int]:
    """Read a per-station file, format (a11,a1,i4,12(i6,a3))."""
    values: dict[tuple[int, int], int] = {}
    with open(path) as fh:
        for line in fh:
            line = line.rstrip('\n')
            if len(line) < 16:
                continue
            year = int(line[12:16])
            for m in range(12):
                field = line[16 + 9 * m: 22 + 9 * m]
                if not field.strip():
                    continue
                v = int(field)
                if v != MISSING:
                    values[(year, m + 1)] = v
    return values


def read_timeline(path: Path) -> list[tuple[tuple[int, int, int], str]]:
    """Read a .his file into [(begin date, obs-time label)], with consecutive
    rows of the same observation time merged.  A row without a usable
    observation time inherits the one before it, as TOBMain does."""
    rows: list[tuple[tuple[int, int, int], str]] = []
    with open(path) as fh:
        for line in fh:
            if len(line) < 31:
                continue
            line = f'{line.rstrip(chr(10)):<82s}'
            try:
                beg = (int(line[14:18]), int(line[18:20]), int(line[20:22]))
            except ValueError:
                continue
            label = line[77:81].strip()
            if label in ZERO_LABELS:
                label = '24HR'
            rows.append((beg, label))
    rows.sort(key=lambda r: r[0])
    out: list[tuple[tuple[int, int, int], str]] = []
    for beg, label in rows:
        if not label:
            if not out:
                continue
            label = out[-1][1]
        if out and out[-1][1] == label:
            continue
        if out and out[-1][0] == beg:
            out[-1] = (beg, label)
            continue
        out.append((beg, label))
    return out


def read_csv_months(path: Path) -> set[tuple[int, int]]:
    """The (year, month) cells that hold a value in a site CSV (year,Jan..Dec)."""
    out: set[tuple[int, int]] = set()
    if not path.exists():
        return out
    with open(path) as fh:
        for line in fh:
            cols = line.rstrip('\n').split(',')
            if not cols[0].isdigit():
                continue
            for m in range(1, min(13, len(cols))):
                if cols[m].strip() not in ('', '-9999'):
                    out.add((int(cols[0]), m))
    return out


def drop_unplotted(timeline, plotted):
    """Remove the regimes that touch no plotted month, then merge neighbours
    that now carry the same observation time.  The chart shows a month only
    when QCU and QCF both hold it, so such a regime changes no plotted value;
    it would only add a transition marker inside a gap in the data."""
    kept = []
    for i, (beg, label) in enumerate(timeline):
        end = timeline[i + 1][0] if i + 1 < len(timeline) else (9999, 1, 1)
        if any((y, m, calendar.monthrange(y, m)[1]) >= beg and (y, m, 1) < end
               for y, m in plotted):
            if kept and kept[-1][1] == label:
                continue
            kept.append((beg, label))
    return kept


def regime_offsets(timeline, offsets):
    """For each regime, the modal offset of each calendar month over the
    months that lie completely inside it.  Returns a list of 12-lists whose
    entries are None where the regime holds no complete month of data."""
    counters = [[Counter() for _ in range(12)] for _ in timeline]
    for (y, m), off in offsets.items():
        first, last = (y, m, 1), (y, m, calendar.monthrange(y, m)[1])
        idx = -1
        for i, (beg, _) in enumerate(timeline):
            if beg <= first:
                idx = i
            else:
                break
        if idx < 0:
            continue
        if idx + 1 < len(timeline) and timeline[idx + 1][0] <= last:
            continue  # a transition falls inside this month
        counters[idx][m - 1][off] += 1
    result = []
    for regime in counters:
        vals = []
        for c in regime:
            if not c:
                vals.append(None)
                continue
            top = max(c.values())
            # Ties: prefer the value nearest the mean, then the smaller one.
            mean = sum(k * n for k, n in c.items()) / sum(c.values())
            vals.append(min((k for k, n in c.items() if n == top),
                            key=lambda k: (abs(k - mean), k)))
        result.append(vals)
    return result


def read_basis(basis_dir: Path, sid: str) -> dict[str, list]:
    """The solver's per-code monthly offsets for one station, from the newest
    <base>/intermediate/tob_basis/<id>/*.json.  {} when there is none."""
    files = sorted((basis_dir / sid).glob('*.json'), key=lambda p: p.stat().st_mtime)
    if not files:
        return {}
    try:
        bases = json.loads(files[-1].read_text()).get('bases') or []
        table = bases[0]['code_offsets']
    except (ValueError, KeyError, IndexError):
        return {}
    out = {code: [mm.get(str(m)) for m in range(1, 13)] for code, mm in table.items()}
    out.setdefault('24HR', [0] * 12)
    return out


def fill_gaps(timeline, per_regime, basis):
    """Fill calendar months that a regime never observes completely.  Such a
    value shows only inside a month that holds a transition.  Take it from
    another regime of the same code, then from the solver's basis table;
    without either, use 0."""
    by_code: dict[str, list[Counter]] = {}
    for (_, label), vals in zip(timeline, per_regime):
        cs = by_code.setdefault(label, [Counter() for _ in range(12)])
        for m, v in enumerate(vals):
            if v is not None:
                cs[m][v] += 1
    filled, n_zero = [], 0
    for (_, label), vals in zip(timeline, per_regime):
        row = []
        for m, v in enumerate(vals):
            if v is None:
                c = by_code[label][m]
                if c:
                    v = c.most_common(1)[0][0]
                else:
                    v = (basis.get(label) or [None] * 12)[m]
                if v is None:
                    v = 0
                    if label != '24HR':
                        n_zero += 1
            row.append(v)
        filled.append(row)
    return filled, n_zero


def chart_value(timeline, rows, y, m):
    """Port of _computeTobMap in docs/js/adj-chart.js for one month."""
    days = calendar.monthrange(y, m)[1]
    base = 0
    for (beg, _), adj in zip(timeline, rows):
        if beg <= (y, m, 1):
            base = adj[m - 1]
    inside = [(beg, adj) for (beg, _), adj in zip(timeline, rows)
              if beg[0] == y and beg[1] == m and 2 <= beg[2] <= days]
    if not inside:
        return base
    day_start, prev, wsum = 1, base, 0
    for beg, adj in inside:
        wsum += prev * (beg[2] - day_start)
        prev = adj[m - 1]
        day_start = beg[2]
    wsum += prev * (days - day_start + 1)
    x = wsum / days
    return math.floor(x + 0.5)  # JS Math.round: a half rounds up


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--base', required=True, type=Path,
                    help='noaa-pha base directory (histories + TOBMain output)')
    ap.add_argument('--out', type=Path, default=root / 'docs' / 'data' / 'tob')
    ap.add_argument('--stations', type=Path, default=root / 'docs' / 'data' / 'qcf',
                    help='only export stations that have a CSV here; the '
                         'qcu directory is taken from beside it')
    ap.add_argument('--dry-run', action='store_true',
                    help='compute and report, write nothing')
    args = ap.parse_args()

    his_dir = args.base / 'intermediate' / 'history'
    raw_dir = args.base / 'input' / 'raw' / 'tavg'
    tob_dir = args.base / 'intermediate' / 'tob' / 'tavg'
    basis_dir = args.base / 'intermediate' / 'tob_basis'
    for d in (his_dir, raw_dir, tob_dir, args.stations):
        if not d.is_dir():
            print(f'error: no such directory {d}', file=sys.stderr)
            return 2

    wanted: dict[str, str] = {}
    n_his = n_no_tob = n_not_shown = n_flat = n_zero_fill = 0
    n_rows = n_rows_full = 0
    months = Counter()       # chart value - TOBMain value, over all data months
    trans_months = Counter()  # the same, for months that hold a transition

    for his in sorted(his_dir.glob('*.his')):
        sid = his.name[:-4]
        n_his += 1
        if not (args.stations / f'{sid}.csv').exists():
            n_not_shown += 1
            continue
        raw_p, tob_p = raw_dir / f'{sid}.raw.tavg', tob_dir / f'{sid}.tob.tavg'
        if not raw_p.exists() or not tob_p.exists():
            n_no_tob += 1
            continue
        raw, tob = read_station_values(raw_p), read_station_values(tob_p)
        offsets = {k: tob[k] - v for k, v in raw.items() if k in tob}
        plotted = (read_csv_months(args.stations / f'{sid}.csv')
                   & read_csv_months(args.stations.parent / 'qcu' / f'{sid}.csv'))
        full = read_timeline(his)
        timeline = drop_unplotted(full, plotted)
        n_rows_full += len(full)
        n_rows += len(timeline)
        offsets_all = offsets
        offsets = {k: v for k, v in offsets.items() if k in plotted}
        if not timeline or not any(offsets.values()):
            n_flat += 1
            continue
        # Offsets come from the complete timeline and every data month; the
        # kept regimes then take their own rows.
        rows_full, nz = fill_gaps(full, regime_offsets(full, offsets_all),
                                  read_basis(basis_dir, sid))
        row_of = dict(zip((beg for beg, _ in full), rows_full))
        rows = [row_of[beg] for beg, _ in timeline]
        n_zero_fill += nz

        for (y, m), off in offsets.items():
            d = chart_value(timeline, rows, y, m) - off
            months[d] += 1
            if any(b[0] == y and b[1] == m and b[2] >= 2 for b, _ in timeline):
                trans_months[d] += 1

        wanted[sid] = ''.join(
            f'{b[0]:04d}-{b[1]:02d}-{b[2]:02d},{label},{",".join(map(str, adj))}\n'
            for (b, label), adj in zip(timeline, rows))

    existing = {p.stem for p in args.out.glob('*.csv')} if args.out.is_dir() else set()
    n_new = len(set(wanted) - existing)
    n_del = len(existing - set(wanted))
    n_changed = n_same = 0
    if not args.dry_run:
        args.out.mkdir(parents=True, exist_ok=True)
    for sid, text in wanted.items():
        p = args.out / f'{sid}.csv'
        if sid in existing and p.read_text() == text:
            n_same += 1
            continue
        if sid in existing:
            n_changed += 1
        if not args.dry_run:
            p.write_text(text)
    if not args.dry_run:
        for sid in existing - set(wanted):
            (args.out / f'{sid}.csv').unlink()

    total = sum(months.values())
    print(f'histories read            {n_his}')
    print(f'  not shown on the site   {n_not_shown}')
    print(f'  no TOBMain output       {n_no_tob}')
    print(f'  no adjustment           {n_flat}')
    print(f'regimes kept / in history {n_rows} / {n_rows_full}')
    print(f'stations exported         {len(wanted)}')
    print(f'  new / changed / same    {n_new} / {n_changed} / {n_same}')
    print(f'  old files deleted       {n_del}')
    print(f'transition values set to 0 for lack of data  {n_zero_fill}')
    print(f'check: chart value against TOBMain, {total} plotted station-months')
    for d in sorted(months):
        print(f'  {d:+5d}  {months[d]:9d}  {100 * months[d] / total:7.3f}%'
              f'   (transition months: {trans_months.get(d, 0)})')
    return 0


if __name__ == '__main__':
    sys.exit(main())
