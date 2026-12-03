"""BDSubInject – subtitle sync only.

Synchronises an .srt or .sup file to a movie file (.mkv, .m2ts, .mp4, ...), using
one of the movie's own subtitle tracks as the timing reference, or its audio (alass).
The result is written next to the subtitle file; nothing else is touched.
"""
from __future__ import annotations

import bisect
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile

import bdfmt as bf
import bdsubinject as bd
import subsync as sx
from bdsubinject import C, col, say, head, ok, info, step, warn, err, ask, ask_yes, choose, hms

TEXT_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
PGS_CODECS = {"hdmv_pgs_subtitle"}
VIDEO_EXT = (".m2ts", ".mts", ".ts", ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".webm")


def ffprobe_path(ffmpeg):
    if not ffmpeg:
        return None
    p = os.path.join(os.path.dirname(ffmpeg), "ffprobe.exe")
    return p if os.path.exists(p) else shutil.which("ffprobe")


def resolve_video(p):
    """A movie file, or the largest .m2ts of a Blu-ray folder. None if not usable."""
    if os.path.isdir(p):
        stream = os.path.join(bd.find_root(p) or p, "BDMV", "STREAM")
        files = [os.path.join(stream, f) for f in os.listdir(stream)] if os.path.isdir(stream) else []
        files = [f for f in files if f.lower().endswith(".m2ts")]
        if not files:
            err("No movie file found in that folder.")
            return None
        p = max(files, key=os.path.getsize)
        info(f"Blu-ray folder – using the largest clip: {p} ({bd.gb(os.path.getsize(p))})")
        return p
    if not os.path.isfile(p):
        err("No such file.")
        return None
    if not p.lower().endswith(VIDEO_EXT):
        warn("That doesn't look like a video file – trying anyway.")
    return p


def ask_video():
    while True:
        v = resolve_video(ask("🎞️  Movie file (.mkv, .m2ts, .mp4 ... or a Blu-ray folder)", ""))
        if v:
            return v


def ask_subs():
    while True:
        p = ask("💬 Subtitle file to sync (.srt or .sup)", "")
        if not os.path.isfile(p):
            err("No such file.")
            continue
        if os.path.splitext(p)[1].lower() not in (".srt", ".sup"):
            err("Supported: .srt, .sup")
            continue
        return p


def probe_subs(ffprobe, video):
    """Subtitle streams: list of dicts (index, codec, lang, title)."""
    p = subprocess.run([ffprobe, "-v", "error", "-probesize", "100M", "-analyzeduration", "100M",
                        "-show_entries", "stream=index,codec_type,codec_name:stream_tags=language,title",
                        "-of", "json", video], capture_output=True, text=True, errors="replace")
    try:
        streams = json.loads(p.stdout or "{}").get("streams", [])
    except ValueError:
        return []
    out = []
    for s in streams:
        if s.get("codec_type") != "subtitle":
            continue
        tags = s.get("tags") or {}
        out.append({"index": s["index"], "codec": s.get("codec_name", "?"),
                    "lang": tags.get("language", "?"), "title": tags.get("title", "")})
    return out


def extract_refs(ffmpeg, video, streams, workdir):
    """Extract all usable subtitle tracks in one pass. Returns [(label, intervals)]."""
    cmd = [ffmpeg, "-v", "error", "-y", "-probesize", "100M", "-analyzeduration", "100M", "-i", video]
    files = []
    for s in streams:
        if s["codec"] in PGS_CODECS:
            f = os.path.join(workdir, f"ref_{s['index']}.sup")
            cmd += ["-map", f"0:{s['index']}", "-c", "copy", "-f", "sup", f]
        elif s["codec"] in TEXT_CODECS:
            f = os.path.join(workdir, f"ref_{s['index']}.srt")
            cmd += ["-map", f"0:{s['index']}", "-c:s", "srt", "-f", "srt", f]
        else:
            continue
        files.append((s, f))
    if not files:
        return []
    step("Extracting the movie's subtitle tracks as a timing reference "
         "(reads the whole file – can take a few minutes)...", "📤")
    subprocess.run(cmd, capture_output=True)
    refs = []
    for s, f in files:
        if not os.path.exists(f) or not os.path.getsize(f):
            continue
        try:
            if f.endswith(".sup"):
                iv = sx.pgs_intervals(bf.display_sets(bf.read_sup(f)))
            else:
                iv = [(a, b) for a, b, _ in sx.parse_srt(f)]
        except Exception:
            continue
        kind = "PGS" if f.endswith(".sup") else "text"
        label = f"#{s['index']}  {s['lang']:4s} {kind:4s} {len(iv):5d} subtitles"
        if s["title"]:
            label += f"  ({s['title']})"
        refs.append((label, iv))
    return refs


class FileRef:
    """Duck-types bdsubinject.Reference.pick() for subtitle tracks taken from a file."""

    def __init__(self, refs):
        self.refs = [r for r in refs if len(r[1]) >= 20]

    def pick(self, n_subs):
        if not self.refs:
            warn("No usable subtitle track in the movie to sync against.")
            return None
        default = min(range(len(self.refs)), key=lambda i: abs(len(self.refs[i][1]) - n_subs)) + 1
        info(f"Your file has {n_subs} subtitles; the closest count is suggested.")
        i = choose("Reference track", [r[0] for r in self.refs], default)
        return self.refs[i - 1][1]


def sync_audio(tools, ffprobe, video, path, workdir, split=False):
    """alass against the movie's audio. Returns (path_to_use, synced)."""
    items = sx.parse_srt(path)
    if not items:
        err("No subtitles found.")
        return path, False
    syncdir = os.path.join(workdir, "sync")
    os.makedirs(syncdir, exist_ok=True)
    norm = os.path.join(syncdir, "input.utf8.srt")
    out = os.path.join(syncdir, "audio_synced.srt")
    sx.write_srt(items, norm)
    env = dict(os.environ, ALASS_FFMPEG_PATH=tools["ffmpeg"], ALASS_FFPROBE_PATH=ffprobe)
    step("Synchronising with alass against the movie's audio "
         "(decodes the whole soundtrack – a few minutes)...", "🔗")
    # against audio, split detection easily goes wrong (jumps of tens of seconds),
    # so by default the whole file gets one shift
    cmd = [tools["alass"]] + ([] if split else ["--no-split"]) + [video, norm, out]
    p = subprocess.run(cmd, capture_output=True, text=True,
                       errors="replace", env=env)
    if p.returncode != 0 or not os.path.exists(out):
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-3:]
        err("alass failed: " + " / ".join(tail))
        return path, False
    new = sx.parse_srt(out)
    if len(new) == len(items):
        d = [b[0] - a[0] for a, b in zip(items, new)]
        rng = f" (from {min(d):+.3f} to {max(d):+.3f} s)" if max(d) - min(d) > 0.01 else ""
        say(col(f"  📊 Shift applied: {statistics.median(d):+.3f} s{rng}", C.GREEN))
    ok("Subtitles synchronised to the audio.")
    return out, True


def sup_via_srt(sets, sync_fn, workdir):
    """Sync a SUP by syncing a stand-in SRT of its on-screen intervals, then moving every
    display set by the shift of the interval it belongs to. Returns new sets or None."""
    iv = sx.pgs_intervals(sets)
    if not iv:
        err("No subtitles found in the SUP.")
        return None
    stand_in = os.path.join(workdir, "sup_intervals.srt")
    sx.write_srt([[a, b, [str(i)]] for i, (a, b) in enumerate(iv, 1)], stand_in)
    out, synced = sync_fn(stand_in)
    if not synced:
        return None
    new = sx.parse_srt(out)
    if len(new) == len(iv):
        deltas = [n[0] - o[0] for o, n in zip(iv, new)]
    else:  # some lines were dropped – fall back to one constant shift
        d = [n[0] - o[0] for o, n in zip(iv[len(iv) - len(new):], new)]
        deltas = [statistics.median(d)] * len(iv)
    starts = [a for a, _ in iv]
    out_sets = []
    for ds in sets:
        t = ds[0][0] / 90000
        k = max(0, bisect.bisect_right(starts, t + 0.001) - 1)
        sh = round(deltas[k] * 90000)
        if ds[0][0] + sh < 0:
            continue
        out_sets.append([(pts + sh, (dts + sh) if dts else 0, seg) for pts, dts, seg in ds])
    out_sets.sort(key=lambda ds: ds[0][0])
    return out_sets


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    C.init()
    tools = bd.load_config()
    head("BDSubInject – subtitle sync", "🔗", C.BLUE)
    ffprobe = ffprobe_path(tools["ffmpeg"])
    for k in ("ffmpeg", "alass"):
        v = tools[k]
        say(f"  {'🟢' if v else '🔴'} {k:13s} {v or col('NOT FOUND', C.RED)}")
    if not tools["ffmpeg"] or not ffprobe:
        err('ffmpeg/ffprobe is missing – set the ffmpeg path in config.json ("ffmpeg").')
        return 1
    say()

    video = resolve_video(sys.argv[1].strip('"')) if len(sys.argv) > 1 else None
    video = video or ask_video()
    subs = ask_subs()
    ext = os.path.splitext(subs)[1].lower()

    streams = probe_subs(ffprobe, video)
    usable = [s for s in streams if s["codec"] in PGS_CODECS | TEXT_CODECS]
    if streams:
        info("Subtitle tracks in the movie: " + ", ".join(
            f"#{s['index']} {s['lang']} {s['codec']}" for s in streams))
    else:
        info("The movie has no subtitle tracks.")

    modes = []
    if usable:
        modes.append(("subs", "a subtitle track from the movie – accurate, suggested"))
    if tools["alass"]:
        modes.append(("audio", "the movie's audio (alass) – works without any subtitles in the movie"))
    if not modes:
        err("Nothing to sync against: the movie has no usable subtitle track and alass is not set up.")
        return 1
    say()
    say(col("🎯 Sync against what?", C.BOLD))
    mode = modes[choose("Choice", [m[1] for m in modes]) - 1][0]

    workdir = tempfile.mkdtemp(prefix="bdsubinject_sync_")
    try:
        if mode == "subs":
            ref = FileRef(extract_refs(tools["ffmpeg"], video, usable, workdir))
            if not ref.refs:
                err("Couldn't read any subtitle track from the movie.")
                return 1
            sync_fn = lambda p: bd.sync_srt(tools, ref, p, workdir)
        else:
            info("One shift for the whole file is safest. Allow different shifts only when "
                 "the subtitles are for a different cut (e.g. TV version, extra scenes).")
            split = ask_yes("✂️  Allow different shifts within the film?", False)
            sync_fn = lambda p: sync_audio(tools, ffprobe, video, p, workdir, split)

        stem = os.path.splitext(subs)[0]
        if ext == ".srt":
            out, synced = sync_fn(subs)
            if not synced:
                warn("Nothing written – the original timing was kept.")
                return 1
            dest = ask("💾 Save as", stem + ".synced.srt")
            shutil.copyfile(out, dest)
        else:
            try:
                sets = bf.display_sets(bf.read_sup(subs))
            except Exception as e:
                err(f"Cannot read SUP: {e}")
                return 1
            new = sup_via_srt(sets, sync_fn, workdir)
            if not new:
                warn("Nothing written – the original timing was kept.")
                return 1
            dest = ask("💾 Save as", stem + ".synced.sup")
            bf.write_sup(dest, new, 0)
            a, b = bf.sup_span(new)
            info(f"{len(new)} display sets, {hms(a, True)} → {hms(b, True)}")
        ok(f"Saved: {dest}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    say()
    say(col("🎉 All done!", C.BOLD, C.GREEN))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        say()
        err("Interrupted.")
        sys.exit(1)
