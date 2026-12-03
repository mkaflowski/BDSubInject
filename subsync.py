"""Subtitle synchronisation helpers: SRT I/O, PGS timing, offset estimation, alass."""
from __future__ import annotations

import bisect
import re
import statistics
import subprocess

import bdfmt as bf

_TIME = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")


def read_text(path: str) -> str:
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "cp1250", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def parse_srt(path: str) -> list[list]:
    """Returns [[start_s, end_s, [text lines]], ...] sorted by start."""
    text = read_text(path)
    items = []
    for block in re.split(r"\r?\n\s*\r?\n", text.strip()):
        lines = block.splitlines()
        for i, line in enumerate(lines):
            m = _TIME.search(line)
            if m:
                g = [int(x) for x in m.groups()]
                st = (g[0] * 60 + g[1]) * 60 + g[2] + g[3] / 1000
                en = (g[4] * 60 + g[5]) * 60 + g[6] + g[7] / 1000
                items.append([st, en, lines[i + 1:]])
                break
    items.sort(key=lambda x: x[0])
    return items


def _ts(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def write_srt(items, path: str):
    with open(path, "w", encoding="utf-8") as f:
        for n, (st, en, lines) in enumerate(items, 1):
            f.write(f"{n}\n{_ts(st)} --> {_ts(en)}\n" + "\n".join(lines or ["."]) + "\n\n")


def shift_srt(items, offset: float):
    return [[st + offset, en + offset, lines] for st, en, lines in items if en + offset > 0]


def pgs_intervals(sets) -> list[tuple[float, float]]:
    """On-screen intervals (seconds) of a PGS stream, from its display sets."""
    out, cur = [], None
    for ds in sets:
        pcs = next((s for s in ds if s[2][0] == 0x16), None)
        if not pcs or len(pcs[2]) < 14:
            continue
        t = pcs[0] / 90000
        n_obj = pcs[2][13]
        if n_obj:
            if cur is None:
                cur = t
        elif cur is not None:
            if t - cur > 0.05:
                out.append((cur, t))
            cur = None
    return out


def estimate_offset(sub_starts, ref_starts, max_shift=180.0, bin_s=0.1) -> float | None:
    """Constant offset (sub - ref) in seconds: mode of pairwise start differences,
    refined with the median of the matches. None if nothing lines up."""
    if not sub_starts or not ref_starts:
        return None
    ref = sorted(ref_starts)
    hist = {}
    for s in sub_starts:
        lo = bisect.bisect_left(ref, s - max_shift)
        hi = bisect.bisect_right(ref, s + max_shift)
        for r in ref[lo:hi]:
            k = round((s - r) / bin_s)
            hist[k] = hist.get(k, 0) + 1
    if not hist:
        return None
    # smooth over neighbouring bins
    best = max(hist, key=lambda k: hist.get(k - 1, 0) + hist[k] + hist.get(k + 1, 0))
    guess = best * bin_s
    near = [d for d in _deltas(sub_starts, ref, guess) if abs(d - guess) < 0.5]
    return statistics.median(near) if near else guess


def _deltas(sub_starts, ref_sorted, around=0.0):
    out = []
    for s in sub_starts:
        x = s - around
        i = bisect.bisect_left(ref_sorted, x)
        cands = [ref_sorted[j] for j in (i - 1, i) if 0 <= j < len(ref_sorted)]
        if cands:
            r = min(cands, key=lambda c: abs(x - c))
            out.append(s - r)
    return out


def match_stats(sub_starts, ref_starts, tol=0.3):
    """(median delta of matched starts, fraction of subtitles within tol of a reference start)."""
    ref = sorted(ref_starts)
    d = _deltas(sub_starts, ref)
    near = [x for x in d if abs(x) <= 2.0]
    within = sum(1 for x in d if abs(x) <= tol)
    med = statistics.median(near) if near else None
    return med, (within / len(sub_starts) if sub_starts else 0.0)


def run_alass(alass: str, ref_srt: str, in_srt: str, out_srt: str) -> bool:
    p = subprocess.run([alass, ref_srt, in_srt, out_srt], capture_output=True,
                       text=True, errors="replace")
    return p.returncode == 0
