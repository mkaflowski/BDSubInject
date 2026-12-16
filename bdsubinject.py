"""BDSubInject – add subtitles (SUP/SRT) to a movie from a Blu-ray backup, then build an
ISO / burn a disc.

Variant A: movie only (no menus) via tsMuxeR -> ISO, with track selection.
Variant B: the whole disc with its original menus; the main clip is remuxed with an
           extra PGS track, playlists and CLPI are patched, ISO via ImgBurn.
           Branching mode (experimental): several cuts sharing clips – every clip of
           the chosen playlists is remuxed with its part of each cut's subtitles.

Usage:  python bdsubinject.py ["path to the folder containing BDMV"]
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time

import bdfmt as bf
import subsync as sx

HERE = os.path.dirname(os.path.abspath(__file__))

DISCS = [("BD-25", 25_025_314_816), ("BD-50", 50_050_629_632),
         ("BD-100 (BDXL)", 100_103_356_416)]
RESERVE = 150_000_000  # headroom for the UDF file system
TIGHT = 0.02           # under 2% free: "tight fit" (the estimate may be off)
# testing only: BDSUBINJECT_TEST_CUT=90s limits the remux to 90 s
TEST_CUT = ([f"--cut-end={os.environ['BDSUBINJECT_TEST_CUT']}"]
            if os.environ.get("BDSUBINJECT_TEST_CUT") else [])

TOOL_DEFAULTS = {
    "ffmpeg": [r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
               r"C:\Program Files\ffmpeg\bin\ffmpeg.exe", "ffmpeg.exe"],
    "tsmuxer": [r"C:\Program Files\tsMuxeR\tsMuxeR.exe",
                r"C:\Program Files (x86)\tsMuxeR\tsMuxeR.exe", "tsMuxeR.exe"],
    "imgburn": [r"C:\Program Files (x86)\ImgBurn\ImgBurn.exe",
                r"C:\Program Files\ImgBurn\ImgBurn.exe"],
    "subtitleedit": [r"C:\Program Files\Subtitle Edit\SubtitleEdit.exe",
                     r"C:\Program Files (x86)\Subtitle Edit\SubtitleEdit.exe"],
    "alass": ["alass-cli.exe", "alass.exe"],
}


# --------------------------------------------------------------------------- console helpers

def _enable_ansi():
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    if not sys.stdout.isatty():
        return False
    if os.name == "nt":
        try:
            import ctypes
            k = ctypes.windll.kernel32
            h = k.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if k.GetConsoleMode(h, ctypes.byref(mode)):
                k.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        except Exception:
            return False
    return True


class C:
    on = False
    RESET = BOLD = DIM = RED = GREEN = YELLOW = BLUE = MAGENTA = CYAN = ""

    @classmethod
    def init(cls):
        cls.on = _enable_ansi()
        if cls.on:
            cls.RESET, cls.BOLD, cls.DIM = "\033[0m", "\033[1m", "\033[2m"
            cls.RED, cls.GREEN, cls.YELLOW = "\033[91m", "\033[92m", "\033[93m"
            cls.BLUE, cls.MAGENTA, cls.CYAN = "\033[94m", "\033[95m", "\033[96m"


def col(text, *codes):
    return "".join(codes) + str(text) + C.RESET if C.on else str(text)


def say(msg=""):
    print(msg, flush=True)


def head(msg, icon="🎬", color=None):
    color = color or C.MAGENTA
    line = "━" * 70
    say()
    say(col(line, color))
    say(col(f" {icon}  {msg}", C.BOLD, color))
    say(col(line, color))


def ok(msg):
    say(col("  ✅ " + msg, C.GREEN))


def info(msg):
    say(col("  ℹ️  ", C.CYAN) + msg)


def step(msg, icon="⚙️ "):
    say(col(f"  {icon} {msg}", C.BLUE))


def warn(msg):
    say(col("  ⚠️  " + msg, C.YELLOW))


def err(msg):
    say(col("  ❌ " + msg, C.RED, C.BOLD))


def ask(prompt, default=None):
    d = col(f" [{default}]", C.DIM) if default not in (None, "") else ""
    try:
        v = input(col("❓ ", C.CYAN) + col(prompt, C.BOLD) + d + col(": ", C.BOLD)).strip()
    except EOFError:
        say()
        err("No input – exiting.")
        raise SystemExit(1)
    v = v.strip('"').strip("'").strip()
    return v if v else (default if default is not None else "")


def ask_yes(prompt, default=True):
    v = ask(prompt + (" (Y/n)" if default else " (y/N)"), "").lower()
    if not v:
        return default
    return v[0] in "yt"


def choose(prompt, options, default=1):
    """options: list of strings. Returns 1-based index."""
    for i, o in enumerate(options, 1):
        star = col(" ⭐", C.YELLOW) if i == default else ""
        say(f"  {col(f'[{i}]', C.BOLD, C.YELLOW)} {o}{star}")
    while True:
        v = ask(prompt, str(default))
        if v.isdigit() and 1 <= int(v) <= len(options):
            return int(v)
        warn("Enter a number from the list.")


def gb(n):
    return f"{n / 1e9:.2f} GB"


def hms(sec, ms=False):
    sec = max(0.0, sec)
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    if ms:
        return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"
    return f"{int(h)}:{int(m):02d}:{int(s):02d}"


def fit_text(size):
    out = []
    for name, cap in DISCS:
        usable = cap - RESERVE
        if size <= usable:
            if usable - size < cap * TIGHT:
                out.append(col(f"💿 {name} ✓ ({gb(usable - size)} free – TIGHT FIT)", C.YELLOW))
            else:
                out.append(col(f"💿 {name} ✓ ({gb(usable - size)} free)", C.GREEN))
        else:
            out.append(col(f"{name} ✗", C.RED))
    return "  ".join(out)


def smallest_disc(size):
    for name, cap in DISCS:
        if size <= cap - RESERVE:
            return name
    return None


# --------------------------------------------------------------------------- tools

# Subtitle style for SRT -> SUP conversion (overridden by "sup_style" in config.json).
# "use_subtitle_edit_settings": true = use whatever is saved in SE's Blu-ray export dialog.
SUP_STYLE = {
    "use_subtitle_edit_settings": False,
    "font": "Arial",
    "size": 55,
    "bold": False,
    "border": 3,                  # like "Normal, width=N" in Subtitle Edit
    "color": "#EBEBEB",
    "border_color": "#000000",
    "shadow": 2,                  # shadow width
    "shadow_alpha": 200,
    "bottom_margin_pct": "auto",  # number (% of frame height) or "auto"
    "auto_margin_pct": 5,         # auto: distance above the picture's bottom edge, % of its height
    "line_height": "auto",        # or a number; auto = about 0.95 x size
    "min_gap_ms": 100,            # minimum gap between subtitles (0 = don't fix)
}


def load_config():
    # config.json (local, not in the repo) wins; config.example.json is the fallback
    cfg = {}
    for name in ("config.json", "config.example.json"):
        p = os.path.join(HERE, name)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                cfg = json.load(f)
            break
    tools = {}
    for key, cands in TOOL_DEFAULTS.items():
        found = None
        for c in ([cfg[key]] if cfg.get(key) else []) + cands:
            if os.path.isabs(c) and os.path.exists(c):
                found = c
                break
            if not os.path.isabs(c):
                w = shutil.which(c)
                if w:
                    found = w
                    break
        tools[key] = found
    style = dict(SUP_STYLE)
    style.update(cfg.get("sup_style") or {})
    tools["style"] = style
    lang = str(cfg.get("default_language") or "pol").strip().lower()
    tools["default_language"] = lang[:3] if len(lang) >= 3 else "pol"
    tools["burn_speed"] = norm_speed(cfg.get("burn_speed")) or "4x"
    return tools


def norm_speed(v):
    """'4', '4x', 4, 'max' -> '4x' / 'MAX'; None if invalid."""
    v = str(v or "").strip().lower()
    if v in ("max", "maximum"):
        return "MAX"
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*x?", v)
    return f"{m.group(1)}x" if m else None


# --------------------------------------------------------------------------- temp folders

_TEMP_DIRS = []


def temp_dir(path):
    """Create a fresh temp folder (removing a leftover from an interrupted run);
    it is deleted on exit, also after an error or Ctrl+C."""
    if os.path.exists(path):
        shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, exist_ok=True)
    _TEMP_DIRS.append(path)
    return path


def cleanup_temp():
    if os.environ.get("BDSUBINJECT_KEEP_TEMP"):  # testing: keep the work files
        _TEMP_DIRS.clear()
        return
    for p in reversed(_TEMP_DIRS):
        if os.path.exists(p):
            shutil.rmtree(p, ignore_errors=True)
            if os.path.exists(p):
                warn(f"Couldn't delete the temp folder {p} – delete it by hand.")
    _TEMP_DIRS.clear()


def _existing_dir(path):
    p = os.path.abspath(path)
    while not os.path.isdir(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p


def space_ok(needs):
    """needs: [(path, bytes)]. Sums per drive and warns where there isn't enough room.
    Returns False if the user decides to stop."""
    per = {}
    for path, n in needs:
        d = _existing_dir(path)
        key = os.path.splitdrive(d)[0].lower() or d
        per.setdefault(key, [d, 0])[1] += n
    short = False
    for key, (d, n) in per.items():
        free = shutil.disk_usage(d).free
        if free < n:
            warn(f"{key.upper()} needs about {gb(n)}, only {gb(free)} free.")
            short = True
    return not short or ask_yes("Continue anyway?", False)


def run(cmd, cwd=None):
    say(col("  ▶ " + " ".join(f'"{c}"' if " " in str(c) else str(c) for c in cmd), C.DIM))
    p = subprocess.run(cmd, cwd=cwd)
    return p.returncode


# --------------------------------------------------------------------------- disc analysis

class Disc:
    def __init__(self, root):
        self.root = root
        self.bdmv = os.path.join(root, "BDMV")
        self.playlists = {}
        for fn in sorted(os.listdir(os.path.join(self.bdmv, "PLAYLIST"))):
            if fn.lower().endswith(".mpls"):
                try:
                    pl = bf.parse_mpls(os.path.join(self.bdmv, "PLAYLIST", fn))
                    self.playlists[pl.name] = pl
                except Exception as e:  # noqa
                    warn(f"Skipping {fn}: {e}")
        self.clips = {}

    def clip(self, name) -> bf.ClipInfo:
        if name not in self.clips:
            self.clips[name] = bf.parse_clpi(os.path.join(self.bdmv, "CLIPINF", name + ".clpi"))
        return self.clips[name]

    def m2ts(self, name):
        return os.path.join(self.bdmv, "STREAM", name + ".m2ts")

    def total_size(self):
        t = 0
        for dp, _, fns in os.walk(self.root):
            for fn in fns:
                t += os.path.getsize(os.path.join(dp, fn))
        return t

    def pl_size(self, pl) -> int:
        """Bytes of video data the playlist plays (part of each clip it uses)."""
        total = 0
        for it in pl.items:
            try:
                c = self.clip(it.clip)
                sz = os.path.getsize(self.m2ts(it.clip))
            except OSError:
                continue
            frac = it.duration / c.duration if c.duration > 0 else 1.0
            total += int(sz * min(1.0, max(0.0, frac)))
        return total

    def pl_langs(self, pl) -> str:
        it = max(pl.items, key=lambda i: i.duration)
        a = [e.lang for e in it.entries if e.kind == "audio"]
        p = [e.lang for e in it.entries if e.kind == "pg"]
        return f"🔊 {','.join(a) or '-'}  💬 {','.join(p) or '-'}"

    def candidates(self):
        """Unique playlists >= 60 s: big ones first (>= 25% of the largest, which filters
        out galleries/menus with lots of chapters), then by chapter count, then size."""
        seen, out = set(), []
        for pl in self.playlists.values():
            key = tuple((i.clip, i.in_time, i.out_time) for i in pl.items)
            if key in seen or pl.duration < 60:
                continue
            seen.add(key)
            out.append(pl)
        sizes = {p.name: self.pl_size(p) for p in out}
        big = max(sizes.values(), default=0) * 0.25
        out.sort(key=lambda p: (sizes[p.name] < big, -len(p.chapters()), -sizes[p.name], p.name))
        return out, sizes


def find_root(path):
    path = os.path.abspath(path)
    if os.path.basename(path).upper() == "BDMV":
        path = os.path.dirname(path)
    if os.path.isdir(os.path.join(path, "BDMV", "PLAYLIST")):
        return path
    for dp, dns, _ in os.walk(path):
        if "BDMV" in dns and os.path.isdir(os.path.join(dp, "BDMV", "PLAYLIST")):
            return dp
    return None


class Track:
    def __init__(self, st: bf.ClipStream, size: int):
        self.pid = st.pid
        self.coding_type = st.coding_type
        self.kind = st.kind
        self.codec = st.codec
        self.lang = st.lang
        self.size = size
        self.keep = True
        self.core = False  # DTS-HD -> DTS core / TrueHD -> AC3 core

    def core_possible(self):
        return self.coding_type in (0x85, 0x86, 0x83)

    def eff_size(self, duration):
        if not self.keep:
            return 0
        if self.core:
            kbps = 1536 if self.coding_type in (0x85, 0x86) else 640
            return int(duration * kbps * 1000 / 8 * 1.04)
        return self.size


class NewSub:
    def __init__(self, sup, lang, sets, size, synced=False, shift=0.0):
        self.sup = sup
        self.lang = lang
        self.sets = sets
        self.size = size
        self.synced = synced   # timing already matched to the playlist timeline
        self.shift = shift     # seconds to add (playlist timeline)


KIND_ICON = {"video": "🎞️ ", "audio": "🔊", "pg": "💬"}


# --------------------------------------------------------------------------- subtitles

class Reference:
    """The disc's own PGS subtitle tracks of the main clip, on the playlist timeline,
    used as timing reference for synchronisation."""

    def __init__(self, tools, disc, pl, main_idx, workdir):
        self.tools, self.disc, self.pl, self.main_idx = tools, disc, pl, main_idx
        self.workdir = workdir
        self.tracks = None

    def available(self):
        clip = self.disc.clip(self.pl.items[self.main_idx].clip)
        return any(s.kind == "pg" for s in clip.streams)

    def load(self):
        if self.tracks is not None:
            return self.tracks
        self.tracks = []
        item = self.pl.items[self.main_idx]
        clip = self.disc.clip(item.clip)
        pgs = [s for s in clip.streams if s.kind == "pg"]
        if not pgs:
            return self.tracks
        src = os.path.normpath(self.disc.m2ts(item.clip))
        outdir = os.path.join(self.workdir, "reference")
        meta = os.path.join(self.workdir, "reference.meta")
        with open(meta, "w", encoding="utf-8") as f:
            f.write("MUXOPT --demux\n")
            for s in pgs:
                f.write(f'S_HDMV/PGS, "{src}", track={s.pid}\n')
        step("Extracting the disc's subtitle tracks as a timing reference "
             "(reads the whole movie file – a few minutes)...", "📤")
        subprocess.run([self.tools["tsmuxer"], meta, outdir], capture_output=True)
        # demuxed PGS is on the clip timeline -> move to the playlist timeline
        base = self.pl.item_start(self.main_idx) - (item.in_time - clip.start) / bf.TICKS
        for s in pgs:
            f = os.path.join(outdir, f"{item.clip}.track_{s.pid}.sup")
            if not os.path.exists(f):
                continue
            try:
                iv = sx.pgs_intervals(bf.display_sets(bf.read_sup(f)))
            except Exception:
                continue
            self.tracks.append((s.pid, s.lang, [(a + base, b + base) for a, b in iv]))
        return self.tracks

    def pick(self, n_subs):
        tracks = [t for t in self.load() if len(t[2]) >= 20]
        if not tracks:
            warn("No usable subtitle track on the disc to sync against.")
            return None
        default = min(range(len(tracks)), key=lambda i: abs(len(tracks[i][2]) - n_subs)) + 1
        opts = [f"PID 0x{pid:04X}  {lang or '?':4s} {len(iv):5d} subtitles" for pid, lang, iv in tracks]
        info(f"Your file has {n_subs} subtitles; the closest count is suggested.")
        i = choose("Reference track", opts, default)
        return tracks[i - 1][2]


def _report(label, stats, color):
    med, pct = stats
    m = f", median offset {med:+.3f} s" if med is not None else ""
    say(col(f"  📊 {label}: {pct:.0%} of subtitles start within 0.3 s of the reference{m}", color))


def sync_srt(tools, ref: Reference, path, workdir):
    """Sync an SRT to a disc subtitle track. Returns (path_to_use, synced)."""
    items = sx.parse_srt(path)
    if not items:
        err("No subtitles found in the SRT.")
        return path, False
    iv = ref.pick(len(items))
    if not iv:
        return path, False
    ref_starts = [a for a, _ in iv]
    starts = [st for st, _, _ in items]
    before = sx.match_stats(starts, ref_starts)
    _report("Before", before, C.YELLOW)
    off = sx.estimate_offset(starts, ref_starts)
    if off is not None:
        info(f"Estimated constant offset: {off:+.3f} s (your file vs. the reference)")

    syncdir = os.path.join(workdir, "sync")
    os.makedirs(syncdir, exist_ok=True)
    name = os.path.basename(path)
    norm = os.path.join(syncdir, "input.utf8.srt")
    refp = os.path.join(syncdir, "reference.srt")
    out = os.path.join(syncdir, name)   # keep the name: the SUP is named after it
    sx.write_srt(items, norm)
    sx.write_srt([[a, b, ["x"]] for a, b in iv], refp)

    method = None
    if tools.get("alass"):
        step("Synchronising with alass...", "🔗")
        if sx.run_alass(tools["alass"], refp, norm, out) and os.path.exists(out):
            method = "alass"
        else:
            warn("alass failed – falling back to a constant offset.")
    if method is None:
        if off is None:
            warn("Could not line the subtitles up with the reference – keeping the original timing.")
            return path, False
        sx.write_srt(sx.shift_srt(items, -off), out)
        method = f"constant offset {-off:+.3f} s"

    after = sx.match_stats([st for st, _, _ in sx.parse_srt(out)], ref_starts)
    _report(f"After ({method})", after, C.GREEN)
    if after[1] + 0.02 < before[1]:
        warn("The sync made the match worse – keeping the original timing.")
        return path, False
    ok("Subtitles synchronised to the reference track.")
    return out, True


def sync_sup(ref: Reference, sets):
    """Constant-offset sync of a SUP. Returns the shift in seconds or None."""
    iv_sub = sx.pgs_intervals(sets)
    iv = ref.pick(len(iv_sub))
    if not iv:
        return None
    ref_starts = [a for a, _ in iv]
    starts = [a for a, _ in iv_sub]
    before = sx.match_stats(starts, ref_starts)
    _report("Before", before, C.YELLOW)
    off = sx.estimate_offset(starts, ref_starts)
    if off is None:
        warn("Could not line the subtitles up with the reference – keeping the original timing.")
        return None
    after = sx.match_stats([s - off for s in starts], ref_starts)
    _report(f"After (constant offset {-off:+.3f} s)", after, C.GREEN)
    if after[1] + 0.02 < before[1]:
        warn("The sync made the match worse – keeping the original timing.")
        return None
    ok("Subtitles synchronised to the reference track.")
    return -off


def prepare_subs(tools, workdir, fps, height, pl: bf.Playlist, disc: Disc, main_idx,
                 langs=None, branch=False):
    """Ask for the subtitle files. With `langs` (further cuts of a branching disc)
    one file per given language is asked for, timed to this playlist. With `branch`
    the timing is always the whole playlist (each clip gets its part)."""
    item = pl.items[main_idx]
    ref = Reference(tools, disc, pl, main_idx, workdir)
    can_sync = ref.available()
    subs = []
    if langs:
        head(f"Subtitles for {pl.name}.mpls ({hms(pl.duration)})", "💬")
        info("One file per language, timed to this cut (the whole playlist).")
    else:
        head("Subtitles to add", "💬")
        info("Give a .sup (PGS) or .srt file (converted to SUP with Subtitle Edit).")
    while True:
        if langs and len(subs) == len(langs):
            break
        if subs and not langs:
            say()
            if not ask_yes("➕ Add another subtitle file?", False):
                break
        p = ask(f"Subtitle file for #{len(subs) + 1} ({langs[len(subs)]})" if langs else "Subtitle file", "")
        if not p:
            warn("No file given.")
            continue
        if not os.path.isfile(p):
            err("No such file.")
            continue
        ext = os.path.splitext(p)[1].lower()
        if ext not in (".srt", ".sup"):
            err("Supported: .sup, .srt")
            continue
        if ext == ".srt" and not tools["subtitleedit"]:
            err("Subtitle Edit not found – give a ready .sup file.")
            continue
        want_sync = can_sync and ask_yes("  🔗 Sync the timing to a subtitle track from the disc?", True)
        synced, shift = False, 0.0
        if ext == ".srt":
            if want_sync:
                p, synced = sync_srt(tools, ref, p, workdir)
            sup = convert_srt(tools, p, workdir, fps, height, disc.m2ts(item.clip))
            if not sup:
                continue
            p = sup
        lang = langs[len(subs)] if langs else \
            ask("  Language (3 letters, ISO 639-2)", tools["default_language"]).lower()[:3]
        try:
            segs = bf.read_sup(p)
        except Exception as e:
            err(f"Cannot read SUP: {e}")
            continue
        sets = bf.display_sets(segs)
        if ext == ".sup" and want_sync:
            sh = sync_sup(ref, sets)
            if sh is not None:
                synced, shift = True, sh
        a, b = bf.sup_span(sets)
        ok(f"{len(sets)} display sets, {hms(a, True)} → {hms(b, True)}, {os.path.getsize(p) / 1e6:.1f} MB")
        subs.append(NewSub(p, lang, sets, os.path.getsize(p), synced, shift))

    # timing reference for files that were not synchronised
    clip = disc.clip(item.clip)
    diff = pl.item_start(main_idx) - (item.in_time - clip.start) / bf.TICKS
    unsynced = [s for s in subs if not s.synced]
    if unsynced and abs(diff) >= 0.04 and not branch:
        say()
        say(col("⏱️  What are the subtitle timings relative to?", C.BOLD))
        c = choose("Choice", [
            f"the whole playlist {pl.name}.mpls (MakeMKV, .mkv remux) – most common",
            f"the {item.clip}.m2ts file alone (subtitles will start {diff:+.3f} s later)"])
        if c == 2:
            for s in unsynced:
                s.shift += diff
    extra = ask("Extra subtitle shift in ms (e.g. -500)", "0")
    try:
        for s in subs:
            s.shift += float(extra) / 1000
    except ValueError:
        pass
    return subs


def argb(hexcol: str) -> int:
    v = int(hexcol.lstrip("#"), 16)
    if len(hexcol.lstrip("#")) <= 6:
        v |= 0xFF000000
    return v - (1 << 32) if v & 0x80000000 else v


def fix_srt_gaps(srt, out, gap_ms):
    """Shortens a subtitle if the next one starts less than gap_ms after it.
    Returns the number of fixes."""
    raw = open(srt, "rb").read()
    for enc in ("utf-8-sig", "cp1250"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    blocks = [b for b in re.split(r"\r?\n\s*\r?\n", text.strip()) if b.strip()]
    tre = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")
    items = []
    for b in blocks:
        lines = b.splitlines()
        for i, l in enumerate(lines):
            m = tre.search(l)
            if m:
                g = [int(x) for x in m.groups()]
                st = ((g[0] * 60 + g[1]) * 60 + g[2]) * 1000 + g[3]
                en = ((g[4] * 60 + g[5]) * 60 + g[6]) * 1000 + g[7]
                items.append([st, en, lines[i + 1:]])
                break
    items.sort(key=lambda x: x[0])
    fixed = 0
    for a, b in zip(items, items[1:]):
        if b[0] - a[1] < gap_ms and b[0] - gap_ms > a[0] + 300:
            a[1] = b[0] - gap_ms
            fixed += 1

    def ts(ms):
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    with open(out, "w", encoding="utf-8") as f:
        for n, (st, en, lines) in enumerate(items, 1):
            f.write(f"{n}\n{ts(st)} --> {ts(en)}\n" + "\n".join(lines) + "\n\n")
    return fixed


def se_settings_path(se):
    portable = os.path.join(os.path.dirname(se), "Settings.xml")
    if os.path.exists(portable):
        return portable
    return os.path.join(os.environ.get("APPDATA", ""), "Subtitle Edit", "Settings.xml")


def se_running():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq SubtitleEdit.exe"],
                         capture_output=True, text=True).stdout
    return "SubtitleEdit.exe" in out


_CROP_CACHE = {}


def detect_picture(ffmpeg, video, frame_h, points=7, seconds=4):
    """Detects black bars (ffmpeg cropdetect). Returns (y, h) of the active picture or None."""
    if video in _CROP_CACHE:
        return _CROP_CACHE[video]
    if not ffmpeg:
        return None
    probe = os.path.join(os.path.dirname(ffmpeg), "ffprobe.exe")
    try:
        dur = float(subprocess.run([probe if os.path.exists(probe) else "ffprobe", "-v", "error",
                                    "-show_entries", "format=duration", "-of", "csv=p=0", video],
                                   capture_output=True, text=True).stdout.strip())
    except Exception:
        dur = 3600.0
    step("Detecting black bars (ffmpeg cropdetect)...", "🔍")
    counts = {}
    for i in range(points):
        t = dur * (0.1 + 0.8 * i / max(1, points - 1))
        out = subprocess.run([ffmpeg, "-hide_banner", "-ss", f"{t:.1f}", "-i", video, "-t", str(seconds),
                              "-vf", "cropdetect=24:2:0", "-an", "-sn", "-f", "null", "-"],
                             capture_output=True, text=True, errors="replace").stderr
        for m in re.finditer(r"crop=(\d+):(\d+):(\d+):(\d+)", out):
            key = (int(m.group(4)), int(m.group(2)))  # crop=w:h:x:y -> (y, h)
            counts[key] = counts.get(key, 0) + 1
    total = sum(counts.values())
    if not total:
        _CROP_CACHE[video] = None
        return None
    # largest picture among the frequent results (dark scenes give a smaller h)
    frequent = [k for k, c in counts.items() if c >= total * 0.05]
    y, h = max(frequent, key=lambda k: k[1])
    if h >= frame_h - 8:
        y, h = 0, frame_h
    _CROP_CACHE[video] = (y, h)
    return y, h


def auto_margin_pct(tools, video, frame_h):
    style = tools["style"]
    pct_in = float(style.get("auto_margin_pct", 5))
    pic = detect_picture(tools.get("ffmpeg"), video, frame_h)
    if not pic:
        warn("Could not detect the bars – using a 10% margin.")
        return 10
    y, h = pic
    bar = frame_h - (y + h)
    px = bar + h * pct_in / 100
    pct = max(1, round(px / frame_h * 100))
    if bar > 4:
        ok(f"Picture {h} px tall, bottom bar {bar} px → margin {pct}% ({round(px)} px), subtitles inside the picture")
    else:
        ok(f"No black bars → margin {pct}%")
    return pct


def convert_srt(tools, srt, workdir, fps, height, video=None):
    se = tools["subtitleedit"]
    style = tools["style"]
    width = 3840 if height and height > 1080 else 1920
    h = 2160 if width == 3840 else 1080
    outdir = os.path.join(workdir, "srt2sup")
    os.makedirs(outdir, exist_ok=True)
    src = srt
    gap = int(style.get("min_gap_ms") or 0)
    if gap:
        src = os.path.join(outdir, os.path.basename(srt))
        n = fix_srt_gaps(srt, src, gap)
        ok(f"Subtitle gaps: {n} fixed (min. {gap} ms)")

    settings, original = None, None
    if not style.get("use_subtitle_edit_settings"):
        size = int(style["size"])
        lh = style.get("line_height")
        lh = int(lh) if str(lh).isdigit() else round(size * 0.95)
        scale = 2 if h == 2160 else 1
        margin = style.get("bottom_margin_pct", 10)
        if str(margin).lower() == "auto":
            if "_margin" not in style:
                if video and ask_yes("  Automatic margin (subtitles inside the picture, just above the black bar)?", True):
                    style["_margin"] = auto_margin_pct(tools, video, h)
                else:
                    v = ask("  Bottom margin in %", "10")
                    style["_margin"] = int(v) if v.isdigit() else 10
            margin = style["_margin"]
        values = {
            "ExportBluRayFontName": style["font"], "ExportFontNameOther": style["font"],
            "ExportBluRayFontSize": size * scale, "ExportLastFontSize": size * scale,
            "ExportLastFontBold": "True" if style.get("bold") else "False",
            "ExportLastBorderWidth": int(round(float(style["border"]) * 2)),
            "ExportFontColor": argb(style["color"]),
            "ExportBorderColor": argb(style["border_color"]),
            "ExportShadowColor": argb(style["border_color"]),
            "ExportBluRayShadow": style["shadow"],
            "ExportLastShadowTransparency": style["shadow_alpha"],
            "ExportBluRayBottomMarginPercent": margin,
            "ExportLastLineHeight": lh * scale,
            "ExportLastFrameRate": f"{fps:g}",
        }
        settings = se_settings_path(se)
        if not os.path.exists(settings):
            warn("Subtitle Edit Settings.xml not found – using its defaults.")
            settings = None
        else:
            while se_running():
                if not ask_yes("  Subtitle Edit is open – close it (or it will overwrite the settings). Done?", True):
                    break
            original = open(settings, "rb").read()
            shutil.copy2(settings, os.path.join(workdir, "SubtitleEdit-Settings.backup.xml"))
            text = original.decode("utf-8")
            for k, v in values.items():
                text = re.sub(f"<{k}>[^<]*</{k}>", f"<{k}>{v}</{k}>", text)
            with open(settings, "wb") as f:
                f.write(text.encode("utf-8"))
        info(f"🎨 Style: {style['font']} {size}{' bold' if style.get('bold') else ''}, outline {style['border']}, "
             f"color {style['color']}, shadow {style['shadow']}/{style['shadow_alpha']}, "
             f"margin {margin}%, line {lh}")
    else:
        info("🎨 Style: settings saved in Subtitle Edit's Blu-ray export dialog")
    step("Converting SRT → SUP (Subtitle Edit)...", "🔄")
    try:
        subprocess.run([se, "/convert", src, "Blu-ray sup", f"/outputfolder:{outdir}",
                        f"/resolution:{width}x{h}", f"/fps:{fps:g}", "/overwrite"])
    finally:
        if original is not None:
            with open(settings, "wb") as f:
                f.write(original)
    sup = os.path.join(outdir, os.path.splitext(os.path.basename(srt))[0] + ".sup")
    if not os.path.exists(sup):
        err("Conversion failed.")
        return None
    return sup


# --------------------------------------------------------------------------- option A

def track_menu(tracks, subs, duration, pl_first):
    while True:
        head("Variant A – track selection", "🎚️")
        total = 0
        for i, t in enumerate(tracks, 1):
            mark = col("[x]", C.GREEN, C.BOLD) if t.keep else col("[ ]", C.DIM)
            extra = ""
            if t.core_possible():
                extra = col("  [core only]", C.YELLOW) if t.core else col("  (c = keep core only)", C.DIM)
            sz = t.eff_size(duration)
            total += sz
            line = (f"{i:2d}. {KIND_ICON.get(t.kind, '  ')} {t.kind:5s} {t.codec:10s} {t.lang or '':4s} "
                    f"PID 0x{t.pid:04X}  ~{gb(t.size)}")
            say(f"  {mark} " + (line if t.keep else col(line, C.DIM)) + extra)
        for s in subs:
            say(f"  {col('[x]', C.GREEN, C.BOLD)}  {col('+', C.CYAN)}. 💬 pg    PGS (new)   {s.lang:4s} "
                f"{os.path.basename(s.sup)}  ~{s.size / 1e6:.0f} MB")
            total += int(s.size * 1.1)
        total = int(total * 1.01)
        say()
        say(f"  📦 Estimated size: {col(gb(total), C.BOLD)}")
        say(f"     {fit_text(total)}")
        say(f"  💬 New subtitles {col('BEFORE' if pl_first[0] else 'AFTER', C.BOLD)} the original ones (p = toggle)")
        say()
        v = ask("Number = toggle track, 'c N' = audio core, p, Enter = continue", "").lower()
        if not v:
            return total
        if v == "p":
            pl_first[0] = not pl_first[0]
            continue
        m = re.fullmatch(r"c\s*(\d+)", v)
        if m:
            i = int(m.group(1)) - 1
            if 0 <= i < len(tracks) and tracks[i].core_possible():
                tracks[i].core = not tracks[i].core
                tracks[i].keep = True
            continue
        for part in re.split(r"[ ,]+", v):
            if part.isdigit() and 1 <= int(part) <= len(tracks):
                t = tracks[int(part) - 1]
                if t.kind == "video":
                    warn("Video has to stay.")
                else:
                    t.keep = not t.keep


def estimate_a(tracks, subs, duration):
    return int((sum(t.eff_size(duration) for t in tracks) + sum(s.size * 1.1 for s in subs)) * 1.01)


def run_a(tools, disc, pl, main_idx, tracks, subs, fps, out_iso, label, pl_first, workdir):
    head("Variant A – muxing with tsMuxeR → ISO", "🛠️")
    item = pl.items[main_idx]
    clip = disc.clip(item.clip)
    # If the main clip is nearly the whole playlist, mux the clip alone (tsMuxeR fails
    # joining short clips without audio to the movie). Otherwise mux the playlist.
    single = item.duration >= pl.duration * 0.99 - 0.5
    if single:
        src = os.path.normpath(disc.m2ts(item.clip))
        clip_off = (item.in_time - clip.start) / bf.TICKS
        base = pl.item_start(main_idx) - clip_off  # playlist time -> clip time
        cut = []
        if clip_off > 0.5:
            cut.append(f"--cut-start={int(clip_off * 1000)}ms")
        if (clip.end - item.out_time) / bf.TICKS > 0.5:
            cut.append(f"--cut-end={int((item.out_time - clip.start) / bf.TICKS * 1000)}ms")
        if cut:
            base += clip_off
        info(f"Source: {item.clip}.m2ts (other playlist clips are {pl.duration - item.duration:.1f} s – skipped)")
    else:
        src = os.path.normpath(pl.path)
        base, cut = 0.0, []
        info(f"Source: {pl.name}.mpls")
    sup_lines = []
    for k, s in enumerate(subs):
        path = s.sup
        shift90 = int(round((s.shift - base) * 90000))
        if shift90:
            path = os.path.join(workdir, f"sub{k}_{s.lang}.sup")
            n = bf.write_sup(path, s.sets, shift90)
            ok(f"Subtitles {s.lang} shifted by {shift90 / 90000:+.3f} s: {n} display sets")
        sup_lines.append(f'S_HDMV/PGS, "{path}", fps={fps:g}, lang={s.lang}')

    video = [t for t in tracks if t.kind == "video"][0]
    uhd = video.coding_type == 0x24
    chapters = sorted(set(round(c - base, 3) for c in pl.chapters()
                          if 0 <= c - base < (item.duration if single else pl.duration) - 2))
    if chapters and chapters[0] > 0.5:
        chapters.insert(0, 0.0)
    opts = ["--no-pcr-on-video-pid", "--new-audio-pes", "--blu-ray-v3" if uhd else "--blu-ray",
            "--vbr", "--vbv-len=500", f'--label="{label}"'] + cut
    if chapters:
        opts.append("--custom-chapters=" + ";".join(hms(c, True) for c in chapters))
    lines = ["MUXOPT " + " ".join(opts + TEST_CUT)]
    pg_old = []
    for t in tracks:
        if not t.keep:
            continue
        codec = bf.TSMUXER_CODEC.get(t.coding_type)
        if not codec:
            warn(f"Skipping unsupported track {t.codec} PID 0x{t.pid:04X}")
            continue
        line = f'{codec}, "{src}", track={t.pid}'
        if t.kind == "pg":
            line = f'{codec}, "{src}", fps={fps:g}, track={t.pid}'
        if t.lang and t.kind != "video":
            line += f", lang={t.lang}"
        if t.core:
            line += ", down-to-dts" if t.coding_type in (0x85, 0x86) else ", down-to-ac3"
        (pg_old if t.kind == "pg" else lines).append(line)
    lines += (sup_lines + pg_old) if pl_first[0] else (pg_old + sup_lines)

    meta = os.path.join(workdir, "a.meta")
    with open(meta, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    info("📝 Meta file:")
    for l in lines:
        say(col("     " + l, C.DIM))
    rc = run([tools["tsmuxer"], meta, out_iso])
    if rc != 0 or not os.path.exists(out_iso):
        err(f"tsMuxeR failed ({rc}).")
        if os.path.exists(out_iso):
            os.remove(out_iso)
        return False
    ok(f"Done: {out_iso} ({gb(os.path.getsize(out_iso))})")
    return True


# --------------------------------------------------------------------------- option B

def check_clips(disc, pls, clips):
    """Problems that stop variant B for these clips (remuxed) of these playlists."""
    problems = []
    for c in clips:
        clip = disc.clip(c)
        if clip.stc_count != 1:
            problems.append(f"clip {c} has {clip.stc_count} STC sequences")
        if not any(s.kind == "video" for s in clip.streams):
            problems.append(f"clip {c} has no video")
        for s in clip.streams:
            if s.kind in ("ig", "text", "other") or (s.kind == "video" and s.coding_type == 0x20):
                problems.append(f"clip {c} contains a {s.codec} track (PID 0x{s.pid:04X}) tsMuxeR can't carry over")
    for p in pls:
        if any(it.multi_angle for it in p.items if it.clip in clips):
            problems.append(f"{p.name}.mpls has a multi-angle PlayItem")
        if any(it.counts["pip_pg"] for it in p.items):
            problems.append(f"{p.name}.mpls uses PiP subtitles")
    return problems


def check_b(disc, pl, main_idx):
    """Return (ok, problems, clip_to_remux)."""
    item = pl.items[main_idx]
    problems = check_clips(disc, [pl], [item.clip])
    if sum(1 for it in pl.items if it.clip == item.clip) > 1:
        problems.append(f"clip {item.clip} appears several times in the playlist")
    return (not problems), problems, item.clip


def cut_window(sets, shift90, r0, r1, frame):
    """Display sets of one stream, shifted by shift90, that fall into [r0, r1) (90 kHz,
    clip timeline). A subtitle already on screen at r0 is shown again at r0, one still
    on screen at r1 is cleared just before r1 (a clip must not rely on another clip's
    graphics). Returns (display sets, number of subtitles that could not be carried in)."""
    out, prev, lost = [], None, 0
    for ds in sets:
        t = ds[0][0] + shift90
        if t < r0:
            prev = ds
            continue
        if t >= r1:
            break
        out.append(bf.retime_ds(ds, t))
    if prev is not None and bf.ds_shows(prev) and not (out and out[0][0][0] <= r0 + frame):
        if bf.ds_state(prev) in (bf.EPOCH_START, bf.ACQUISITION_POINT):
            out.insert(0, bf.retime_ds(prev, r0 + frame, epoch_start=True))
        else:
            lost += 1
    if out and bf.ds_state(out[0]) == bf.ACQUISITION_POINT:
        out[0] = bf.retime_ds(out[0], out[0][0][0], epoch_start=True)
    if out and bf.ds_shows(out[-1]):
        out.append(bf.clear_ds(out[-1], max(out[-1][0][0] + frame, r1 - frame)))
    return out, lost


def _minus(lo, hi, covered):
    out = [(lo, hi)]
    for a, b in covered:
        nxt = []
        for x, y in out:
            if b <= x or a >= y:
                nxt.append((x, y))
                continue
            if a > x:
                nxt.append((x, a))
            if b < y:
                nxt.append((b, y))
        out = nxt
    return [(x, y) for x, y in out if y - x > 0.05]


def jobs_single(disc, pl, main_idx, subs, fps):
    """Subtitles for the main clip only: {clip: [display sets per new stream]}."""
    item = pl.items[main_idx]
    clip = disc.clip(item.clip)
    frame = int(round(90000 / fps))
    off = (item.in_time - clip.start) / bf.TICKS
    lo, hi = int(round(off * 90000)), int(round((off + item.duration) * 90000))
    out = []
    for s in subs:
        sh = int(round((s.shift - pl.item_start(main_idx) + off) * 90000))
        out.append(cut_window(s.sets, sh, lo, hi, frame)[0])
    return {item.clip: out}


def jobs_branch(disc, plans, fps):
    """Seamless branching: plans = [(playlist, subs)], the same languages in each.
    Every PlayItem of every playlist gets its part of that playlist's subtitles, moved
    onto the clip's timeline. A clip piece played by several playlists (shared scenes)
    is taken from the first playlist that plays it. Returns {clip: [sets per stream]}."""
    frame = int(round(90000 / fps))
    n = len(plans[0][1])
    jobs, covered, starts = {}, {}, {}
    lost = conflicts = 0
    for pl, subs in plans:
        for idx, it in enumerate(pl.items):
            clip = disc.clip(it.clip)
            off = (it.in_time - clip.start) / bf.TICKS
            lo, hi = off, off + it.duration
            cov = covered.setdefault(it.clip, [])
            ranges = _minus(lo, hi, cov)
            shared = _minus(lo, hi, ranges)  # already covered by an earlier playlist
            js = jobs.setdefault(it.clip, [[] for _ in range(n)])
            starts[it.clip] = min(starts.get(it.clip, lo), lo)
            base = off - pl.item_start(idx)  # playlist time -> clip time
            for k, s in enumerate(subs):
                sh = int(round((s.shift + base) * 90000))
                for r0, r1 in ranges:
                    part, l = cut_window(s.sets, sh, int(round(r0 * 90000)), int(round(r1 * 90000)), frame)
                    js[k] += part
                    lost += l
                for r0, r1 in shared:
                    a, b = r0 * 90000, r1 * 90000
                    mine = sum(1 for ds in s.sets if bf.ds_shows(ds) and a <= ds[0][0] + sh < b)
                    have = sum(1 for ds in js[k] if bf.ds_shows(ds) and a + frame < ds[0][0] < b)
                    if abs(mine - have) > 1:
                        conflicts += 1
                        warn(f"{pl.name}.mpls, clip {it.clip} {hms(r0)}–{hms(r1)} ({s.lang}): "
                             f"{mine} subtitles here, the earlier cut has {have} – keeping the earlier cut's")
            cov += ranges
    for c, js in jobs.items():
        for k in range(n):
            js[k].sort(key=lambda ds: ds[0][0])
            if not js[k]:  # a clip without subtitles still gets the stream
                tpl = next((ds for ds in plans[0][1][k].sets if bf.ds_shows(ds)), None)
                if tpl:
                    js[k] = [bf.clear_ds(tpl, int(round(starts[c] * 90000)) + frame)]
    if lost:
        warn(f"{lost} subtitles on screen across a clip change could not be repeated in the next clip.")
    if not conflicts and len(plans) > 1:
        ok("Shared scenes: the cuts' subtitles agree.")
    return jobs


def estimate_b(disc, clip_name, subs, disc_total):
    return int(disc_total + sum(s.size * 1.1 for s in subs) + 5e6)


def link_or_copy(src, dst, same_volume):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.exists(dst):
        os.remove(dst)
    if same_volume:
        try:
            os.link(src, dst)
            return
        except OSError:
            pass
    shutil.copy2(src, dst)


def run_b(tools, disc: Disc, jobs, langs, fps, out_dir, workdir):
    """jobs: {clip: [display sets per new stream]} – these clips are remuxed with the
    new streams; every playlist that plays them is patched."""
    head("Variant B – rebuilding the disc with menus", "🛠️")
    clips = list(jobs)
    src_rel_skip = set()
    for c in clips:
        for rel in (os.path.join("STREAM", c + ".m2ts"), os.path.join("CLIPINF", c + ".clpi"),
                    os.path.join("BACKUP", "CLIPINF", c + ".clpi")):
            src_rel_skip.add(os.path.normcase(os.path.join("BDMV", rel)))
    affected = [p for p in disc.playlists.values() if any(i.clip in jobs for i in p.items)]
    for p in affected:
        src_rel_skip.add(os.path.normcase(os.path.join("BDMV", "PLAYLIST", p.name + ".mpls")))
        src_rel_skip.add(os.path.normcase(os.path.join("BDMV", "BACKUP", "PLAYLIST", p.name + ".mpls")))

    same_vol = os.path.splitdrive(os.path.abspath(out_dir))[0].lower() == \
        os.path.splitdrive(os.path.abspath(disc.root))[0].lower()
    # remux on the output drive, so the new clips are moved into place, not copied again
    out_abs = os.path.abspath(out_dir)
    mux_root = temp_dir(os.path.join(os.path.dirname(out_abs), f"_bdsubinject_remux_{os.path.basename(out_abs)}"))

    done = {}  # clip -> (new clpi info, PID mapping, new PG PIDs, start delta, m2ts, clpi)
    for n, clip_name in enumerate(clips, 1):
        clip = disc.clip(clip_name)
        if len(clips) > 1:
            step(f"Clip {clip_name}.m2ts ({n}/{len(clips)}, {hms(clip.duration)})", "🎞️ ")
        # 1) subtitles on the clip timeline
        sup_lines = []
        for k, (sets, lang) in enumerate(zip(jobs[clip_name], langs)):
            path = os.path.join(workdir, f"clip{clip_name}_{k}_{lang}.sup")
            bf.write_sets(path, sets)
            shown = sum(1 for ds in sets if bf.ds_shows(ds))
            ok(f"Subtitles {lang}: {shown} subtitles ({len(sets)} display sets) in clip {clip_name}")
            sup_lines.append(f'S_HDMV/PGS, "{path}", fps={fps:g}, lang={lang}')

        # 2) remux the clip
        src = os.path.normpath(disc.m2ts(clip_name))
        video = [s for s in clip.streams if s.kind == "video"][0]
        uhd = video.coding_type == 0x24
        lines = ["MUXOPT " + " ".join([
            "--no-pcr-on-video-pid", "--new-audio-pes", "--blu-ray-v3" if uhd else "--blu-ray",
            "--vbr", "--vbv-len=500", f"--start-time={clip.start}",
            f"--m2tsOffset={int(clip_name)}", "--mplsOffset=900"] + TEST_CUT)]
        for s in clip.streams:
            codec = bf.TSMUXER_CODEC[s.coding_type]
            line = f'{codec}, "{src}", track={s.pid}'
            if s.kind == "pg":
                line = f'{codec}, "{src}", fps={fps:g}, track={s.pid}'
            if s.lang and s.kind != "video":
                line += f", lang={s.lang}"
            lines.append(line)
        lines += sup_lines
        mux_out = os.path.join(mux_root, clip_name)
        meta = os.path.join(workdir, f"b_{clip_name}.meta")
        with open(meta, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        if len(clips) == 1:
            info("📝 Meta file:")
            for l in lines:
                say(col("     " + l, C.DIM))
        rc = run([tools["tsmuxer"], meta, mux_out])
        new_m2ts = os.path.join(mux_out, "BDMV", "STREAM", clip_name + ".m2ts")
        new_clpi = os.path.join(mux_out, "BDMV", "CLIPINF", clip_name + ".clpi")
        if rc != 0 or not os.path.exists(new_m2ts) or not os.path.exists(new_clpi):
            err(f"tsMuxeR failed ({rc}) on clip {clip_name}.")
            return False

        # 3) check the new clip
        nc = bf.parse_clpi(new_clpi)
        mapping, new_pg = {}, []
        for kind in ("video", "audio", "pg"):
            old = [s.pid for s in clip.streams if s.kind == kind]
            new = [s.pid for s in nc.streams if s.kind == kind]
            if len(new) < len(old):
                err(f"The new clip {clip_name} is missing {kind} tracks.")
                return False
            for o_, n_ in zip(old, new):
                if o_ != n_:
                    mapping[o_] = n_
            if kind == "pg":
                new_pg = new[len(old):]
        if len(new_pg) != len(langs):
            err(f"Clip {clip_name}: expected {len(langs)} new PGS tracks, got {len(new_pg)}.")
            return False
        delta = nc.start - clip.start
        ok(f"New clip {clip_name}: start {nc.start} (was {clip.start}, diff {delta / bf.TICKS:+.3f} s), "
           f"end {nc.end} (was {clip.end}); new subtitle PIDs: {', '.join(f'0x{p:04X}' for p in new_pg)}")
        if mapping:
            warn("Changed PIDs: " + ", ".join(f"0x{a:04X}->0x{b:04X}" for a, b in mapping.items()))
        done[clip_name] = (nc, mapping, new_pg, delta, new_m2ts, new_clpi)

    # 4) copy / hardlink the rest of the disc
    step(f"Building the structure in {out_dir} ({'hardlinks' if same_vol else 'copying'})...", "📁")
    for dp, _, fns in os.walk(disc.root):
        for fn in fns:
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, disc.root)
            if os.path.normcase(rel) in src_rel_skip:
                continue
            link_or_copy(full, os.path.join(out_dir, rel), same_vol)

    # 5) playlists
    for p in affected:
        data = bytes(p.data)
        for idx, it in enumerate(p.items):
            if it.clip not in done:
                continue
            nc, _, _, delta, _, _ = done[it.clip]
            tin, tout = it.in_time + delta, it.out_time + delta
            tin = max(tin, nc.start)
            tout = min(tout, nc.end) if nc.end else tout
            data = bf.set_item_fields(data, p, idx, stc_id=0, in_time=tin, out_time=tout)
            if delta:
                data = bf.shift_marks(data, p, idx, delta)
        p2 = bf.parse_mpls(p.path, data)
        for c, (_, mapping, _, _, _, _) in done.items():
            if mapping:
                data = bf.remap_pids(data, p2, {c}, mapping)
                p2 = bf.parse_mpls(p.path, data)
        for k, lang in enumerate(langs):
            data = bf.add_pg_stream(p2, {c: d[2][k] for c, d in done.items()}, lang, set(done))
            p2 = bf.parse_mpls(p.path, data)
        for sub in ("PLAYLIST", os.path.join("BACKUP", "PLAYLIST")):
            dst = os.path.join(out_dir, "BDMV", sub, p.name + ".mpls")
            if os.path.isdir(os.path.dirname(dst)) or sub == "PLAYLIST":
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "wb") as f:
                    f.write(data)
        first = next(it for it in p2.items if it.clip in done)
        pgs = [e for e in first.entries if e.kind == "pg"]
        part = sum(1 for it in p2.items if it.clip in done)
        ok(f"{p.name}.mpls: subtitles in the movie: " + ", ".join(f"#{i} {e.lang}" for i, e in enumerate(pgs, 1))
           + (f"  ({part} of {len(p2.items)} PlayItems)" if len(p2.items) > 1 else ""))

    # 6) clpi + m2ts
    for clip_name, (_, _, _, _, new_m2ts, new_clpi) in done.items():
        for sub in ("CLIPINF", os.path.join("BACKUP", "CLIPINF")):
            d = os.path.join(out_dir, "BDMV", sub)
            if os.path.isdir(d) or sub == "CLIPINF":
                os.makedirs(d, exist_ok=True)
                shutil.copy2(new_clpi, os.path.join(d, clip_name + ".clpi"))
        dst = os.path.join(out_dir, "BDMV", "STREAM", clip_name + ".m2ts")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.exists(dst):
            os.remove(dst)
        shutil.move(new_m2ts, dst)
    shutil.rmtree(mux_root, ignore_errors=True)
    ok(f"Folder ready: {out_dir}")
    return True


# --------------------------------------------------------------------------- ISO / burn

def build_iso_imgburn(imgburn, folder, iso, label):
    cmd = [imgburn, "/MODE", "BUILD", "/BUILDINPUTMODE", "STANDARD", "/BUILDOUTPUTMODE", "IMAGEFILE",
           "/SRC", folder.rstrip("\\") + "\\", "/DEST", iso, "/FILESYSTEM", "UDF",
           "/UDFREVISION", "2.50", "/VOLUMELABEL", label, "/ROOTFOLDER", "YES",
           "/NOIMAGEDETAILS", "/OVERWRITE", "YES", "/START", "/CLOSE"]
    run(cmd)
    return os.path.exists(iso)


def optical_drives():
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-CimInstance Win32_CDROMDrive | ForEach-Object { $_.Drive + '|' + $_.Caption }"],
                             capture_output=True, text=True).stdout
        return [l.split("|", 1) for l in out.splitlines() if "|" in l]
    except Exception:
        return []


def pick_burner(speed="4x"):
    """Ask for the burner and write speed. Returns (drive, speed) or None."""
    drives = optical_drives()
    if not drives:
        err("No burner found.")
        return None
    i = choose("Burner", [f"{d} {c}" for d, c in drives]) if len(drives) > 1 else 1
    drive = drives[i - 1][0]
    info("Slower is safer, especially for dual-layer BD-50 / BD-100 discs.")
    while True:
        sp = norm_speed(ask("⚡ Write speed (e.g. 2x, 4x, 6x, MAX)", speed))
        if sp:
            return drive, sp
        err("Give a number like 4x, or MAX.")


def burn(imgburn, iso, speed="4x"):
    target = pick_burner(speed)
    if not target:
        return
    drive, sp = target
    info(f"💿 Insert a blank disc into {drive} – ImgBurn will wait for it.")
    run([imgburn, "/MODE", "WRITE", "/SRC", iso, "/DEST", drive, "/SPEED", sp, "/VERIFY", "YES",
         "/EJECT", "YES", "/START", "/CLOSESUCCESS"])


def burn_folder(imgburn, folder, label, drive, speed):
    """Burn a disc structure folder straight to a disc (ImgBurn Build mode, no ISO)."""
    info(f"💿 Insert a blank disc into {drive} – ImgBurn will wait for it.")
    run([imgburn, "/MODE", "BUILD", "/BUILDINPUTMODE", "STANDARD", "/BUILDOUTPUTMODE", "DEVICE",
         "/SRC", folder.rstrip("\\") + "\\", "/DEST", drive, "/FILESYSTEM", "UDF",
         "/UDFREVISION", "2.50", "/VOLUMELABEL", label, "/ROOTFOLDER", "YES", "/NOIMAGEDETAILS",
         "/SPEED", speed, "/VERIFY", "YES", "/EJECT", "YES", "/START", "/CLOSESUCCESS"])


def branch_question(disc, pl, main_idx, cands):
    """Seamless branching: offer to subtitle every clip of the playlist and of other
    playlists (cuts) sharing its clips. Returns the chosen playlists or None."""
    item = pl.items[main_idx]
    clips = set(i.clip for i in pl.items)
    outside = pl.duration - item.duration
    related = [p for p in cands if p is not pl and clips & set(i.clip for i in p.items)]
    if outside < 60 and not related:
        return None
    head("Several clips / cuts – seamless branching (experimental)", "🌿")
    info(f"{pl.name}.mpls plays {len(pl.items)} pieces of {len(clips)} clips; "
         f"{hms(outside)} of it is outside the main clip {item.clip}.m2ts.")
    if related:
        info("Other playlists use the same clips (other cuts of the movie?):")
        for p in related:
            pc = set(i.clip for i in p.items)
            say(f"     • {col(p.name + '.mpls', C.BOLD)}  ⏱️ {hms(p.duration)}  "
                f"{len(pc & clips)} of its {len(pc)} clips shared")
    say(col("   Branching mode subtitles every clip of the chosen playlists: each cut gets its own\n"
            "   subtitle file and every clip gets its part of it. Variant B (menus) only.", C.DIM))
    if not ask_yes("🌿 Use branching mode?", bool(related)):
        return None
    sel = [pl]
    for p in related:
        if ask_yes(f"  ➕ Also add subtitles to {p.name}.mpls ({hms(p.duration)})?", True):
            sel.append(p)
    return sel


# --------------------------------------------------------------------------- main

def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    C.init()
    tools = load_config()
    head("BDSubInject – Blu-ray subtitles → ISO / disc", "📀", C.BLUE)
    for k, v in tools.items():
        if k in ("style", "default_language", "burn_speed"):
            continue
        say(f"  {'🟢' if v else '🔴'} {k:13s} {v or col('NOT FOUND', C.RED)}")
    if not tools["tsmuxer"]:
        err('tsMuxeR is missing – set its path in config.json ("tsmuxer").')
        return 1

    src = sys.argv[1] if len(sys.argv) > 1 else ask("Blu-ray backup folder")
    root = find_root(src)
    if not root:
        err("No BDMV structure found there.")
        return 1
    disc = Disc(root)
    disc_total = disc.total_size()
    title = os.path.basename(root.rstrip("\\/"))
    ok(f"Disc: {col(root, C.BOLD)}  ({gb(disc_total)} total)")

    cands, sizes = disc.candidates()
    if not cands:
        err("No playlists longer than a minute.")
        return 1
    head("Movie playlist", "🎞️")
    info("Order: big playlists first, then most chapters, then largest size.")
    opts = []
    for p in cands[:10]:
        clips = "+".join(dict.fromkeys(i.clip for i in p.items))
        if len(clips) > 23:
            clips = clips[:20] + "..."
        sz = sizes[p.name]
        rate = sz * 8 / p.duration / 1e6 if p.duration else 0
        opts.append(f"{col(p.name + '.mpls', C.BOLD)}  ⏱️ {hms(p.duration):>8}  📦 {gb(sz):>9}  "
                    f"{rate:5.1f} Mb/s  📑 {len(p.chapters()):2d} ch.  clips {clips}\n"
                    f"        {disc.pl_langs(p)}")
    pl = cands[choose("Which playlist is the movie", opts) - 1]
    main_idx = max(range(len(pl.items)), key=lambda i: pl.items[i].duration)
    item = pl.items[main_idx]
    clip = disc.clip(item.clip)
    video = next((s for s in clip.streams if s.kind == "video"), None)
    fps = (video.fps if video else None) or 23.976
    height = (video.height if video else None) or 1080

    step("Estimating track sizes...", "📏")
    pid_bytes = {}
    for c in dict.fromkeys(i.clip for i in pl.items):
        for pid, n in bf.sample_pid_bytes(disc.m2ts(c)).items():
            pid_bytes[pid] = pid_bytes.get(pid, 0) + n
    tracks = [Track(s, pid_bytes.get(s.pid, 0)) for s in clip.streams
              if s.kind in ("video", "audio", "pg")]

    workdir = temp_dir(os.path.join(os.path.dirname(root.rstrip("\\/")), f"_bdsubinject_work_{title}"))
    plans = branch_question(disc, pl, main_idx, cands)
    subs = prepare_subs(tools, workdir, fps, height, pl, disc, main_idx, branch=bool(plans))
    tag = "+".join(dict.fromkeys(s.lang.upper() for s in subs))
    if plans:
        langs = [s.lang for s in subs]
        plan_subs = [(pl, subs)]
        for p in plans[1:]:
            mi = max(range(len(p.items)), key=lambda i: p.items[i].duration)
            plan_subs.append((p, prepare_subs(tools, workdir, fps, height, p, disc, mi,
                                              langs=langs, branch=True)))

    okb, problems, clip_name = check_b(disc, pl, main_idx)
    size_a = estimate_a(tracks, subs, pl.duration)
    size_b = estimate_b(disc, clip_name, subs, disc_total)

    if plans:
        branch_clips = list(dict.fromkeys(i.clip for p in plans for i in p.items))
        problems = check_clips(disc, plans, branch_clips)
        if problems:
            err("Branching mode is not possible here: " + "; ".join(problems))
            return 1
        size_b = int(disc_total + sum(s.size * 1.1 for _, ss in plan_subs for s in ss) + 5e6)
        head("Variant B – branching mode", "🌿")
        say(f"  {len(branch_clips)} clips will be remuxed; the disc will be ~{gb(size_b)}  {fit_text(size_b)}")
        variant = "B"
    else:
        head("Variants", "🧭")
        say(col("A) 🎬 Movie only, no menus", C.BOLD) + f" (tsMuxeR → ISO), all tracks: ~{gb(size_a)}")
        say(f"   {fit_text(size_a)}")
        say(col("   (next step lets you drop tracks or keep only the DTS core to fit a smaller disc)", C.DIM))
        say(col("B) 📀 Whole disc with original menus and extras", C.BOLD) + f": ~{gb(size_b)}")
        say(f"   {fit_text(size_b)}")
        if not okb:
            err("   UNAVAILABLE: " + "; ".join(problems))
        elif not tools["imgburn"]:
            warn("   (no ImgBurn – only a folder will be created, no ISO)")
        say(col("   Turn the new subtitles on with the remote (Subtitle button); the disc menu doesn't know them.", C.DIM))
        # single-layer check for the movie alone: as is, or with tracks trimmed
        # (video + first audio, DTS-HD/TrueHD as core only, new subtitles)
        sl_name, sl_cap = DISCS[0]
        a_fits_sl = size_a <= sl_cap - RESERVE
        first_audio = next((t for t in tracks if t.kind == "audio"), None)
        size_min = int((sum(t.size for t in tracks if t.kind == "video")
                        + (int(pl.duration * (1536 if first_audio.coding_type in (0x85, 0x86) else 640) * 125 * 1.04)
                           if first_audio and first_audio.core_possible() else (first_audio.size if first_audio else 0))
                        + sum(s.size * 1.1 for s in subs)) * 1.01)
        a_trim_fits_sl = not a_fits_sl and size_min <= sl_cap - RESERVE
        say()
        label_a = "A – movie only, no menus"
        if a_fits_sl:
            label_a = col(label_a + f"  💡 suggested: fits a single-layer {sl_name} as is", C.GREEN, C.BOLD)
        elif a_trim_fits_sl:
            label_a = col(label_a + f"  💡 fits a single-layer {sl_name} after dropping tracks (~{gb(size_min)})",
                          C.GREEN)
        options = [label_a] + (["B – with original menus"] if okb else [])
        default = 1 if (a_fits_sl or not okb) else 2
        variant = "A" if choose("Variant", options, default) == 1 else "B"

    parent = os.path.dirname(root.rstrip("\\/"))
    label = re.sub(r"[^A-Z0-9_]", "_", title.upper())[:32]

    if variant == "A":
        pl_first = [True]
        size = track_menu(tracks, subs, pl.duration, pl_first)
        out_iso = ask("💾 ISO file", os.path.join(parent, f"{title} [{tag}].iso"))
        if not space_ok([(out_iso, size * 1.02)]):
            return 1
        if not smallest_disc(size) and not ask_yes("It won't fit on any disc. Continue?", False):
            return 1
        t0 = time.time()
        if not run_a(tools, disc, pl, main_idx, tracks, subs, fps, out_iso, label, pl_first, workdir):
            return 1
    else:
        out_dir = ask("📁 Output folder (disc structure)", os.path.join(parent, f"{title} [{tag}]"))
        if os.path.exists(out_dir) and os.listdir(out_dir):
            if not ask_yes(f"{out_dir} is not empty – overwrite?", False):
                return 1
            shutil.rmtree(out_dir)
        same = os.path.splitdrive(os.path.abspath(out_dir))[0].lower() == os.path.splitdrive(root)[0].lower()
        clip_size = sum(os.path.getsize(disc.m2ts(c)) for c in (branch_clips if plans else [clip_name]))
        need_dir = clip_size * 1.02 + (0 if same else disc_total)
        make_iso, direct = False, None
        if tools["imgburn"]:
            say()
            say(col("💿 What next, after the folder is ready?", C.BOLD))
            has_burner = bool(optical_drives())
            c = choose("Choice", [
                f"burn the folder straight to a disc – no ISO, saves {gb(size_b)} and some time"
                + ("" if has_burner else col("  (no burner found)", C.DIM)),
                "make an ISO (ImgBurn) – one file for a NAS/player, burn more copies later",
                "nothing – keep just the folder"], 1 if has_burner else 2)
            make_iso = c == 2
            if c == 1:
                direct = pick_burner(tools["burn_speed"])
                if direct:
                    info("When the folder is ready you can test it in a player before burning.")
        out_iso = None
        if make_iso:
            out_iso = ask("💾 ISO file", os.path.join(parent, f"{title} [{tag}].iso"))
        # the remux is written next to the output folder, then moved into it
        if not space_ok([(out_dir, need_dir)] + ([(out_iso, size_b)] if make_iso else [])):
            return 1
        t0 = time.time()
        if plans:
            jobs = jobs_branch(disc, plan_subs, fps)
        else:
            jobs, langs = jobs_single(disc, pl, main_idx, subs, fps), [s.lang for s in subs]
        if not run_b(tools, disc, jobs, langs, fps, out_dir, workdir):
            return 1
        real = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(out_dir) for f in fs)
        say(f"  📦 Structure size: {col(gb(real), C.BOLD)}  {fit_text(real)}")
        if make_iso:
            step("Building the ISO with ImgBurn (UDF 2.50)...", "💿")
            if not build_iso_imgburn(tools["imgburn"], out_dir, out_iso, label):
                err("ImgBurn didn't create the ISO – you can burn the folder manually (Write files/folders to disc).")
                out_iso = None
            elif ask_yes(f"🗑️  Delete the folder {out_dir} (the ISO exists)?", False):
                shutil.rmtree(out_dir)
        if direct:
            if real + RESERVE > DISCS[-1][1]:
                err("The structure is too big for any disc – not burning.")
            else:
                say()
                info(f"🔎 You can test it first: open {out_dir} in MPC-BE, VLC or PowerDVD.")
                if ask("▶️  Enter = start burning, s = skip burning", "").lower().startswith("s"):
                    info(f"Not burned – the folder stays in {out_dir}.")
                else:
                    burn_folder(tools["imgburn"], out_dir, label, *direct)

    info(f"⏱️  Time: {hms(time.time() - t0)}")
    if variant == "A" or out_iso:
        iso = out_iso
        ok(f"ISO: {iso} ({gb(os.path.getsize(iso))})")
        say(f"     {fit_text(os.path.getsize(iso))}")
        if tools["imgburn"] and ask_yes("🔥 Burn it to a disc now?", False):
            burn(tools["imgburn"], iso, tools["burn_speed"])
    cleanup_temp()
    say()
    say(col("🎉 All done!", C.BOLD, C.GREEN))
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except KeyboardInterrupt:
        say()
        warn("Interrupted.")
        rc = 130
    finally:
        cleanup_temp()
    sys.exit(rc)
