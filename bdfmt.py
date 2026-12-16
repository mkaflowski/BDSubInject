"""Blu-ray structure helpers: MPLS / CLPI parsing and patching, SUP (PGS) files,
and per-PID size estimation of M2TS files.

All times in MPLS/CLPI are 45 kHz ticks; PGS (SUP) timestamps are 90 kHz.
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field

TICKS = 45000  # MPLS/CLPI clock

VIDEO_TYPES = {0x01: "MPEG-1", 0x02: "MPEG-2", 0x1B: "H.264", 0x20: "MVC",
               0xEA: "VC-1", 0x24: "HEVC"}
AUDIO_TYPES = {0x80: "LPCM", 0x81: "AC3", 0x82: "DTS", 0x83: "TrueHD",
               0x84: "E-AC3", 0x85: "DTS-HD HR", 0x86: "DTS-HD MA",
               0xA1: "E-AC3 (sec)", 0xA2: "DTS-HD (sec)"}
PG_TYPE, IG_TYPE, TEXT_TYPE = 0x90, 0x91, 0x92

TSMUXER_CODEC = {0x02: "V_MPEG-2", 0x1B: "V_MPEG4/ISO/AVC", 0xEA: "V_MS/VFW/WVC1",
                 0x24: "V_MPEGH/ISO/HEVC",
                 0x80: "A_LPCM", 0x81: "A_AC3", 0x83: "A_AC3", 0x84: "A_AC3",
                 0x82: "A_DTS", 0x85: "A_DTS", 0x86: "A_DTS",
                 0x90: "S_HDMV/PGS"}

FPS_CODES = {1: 23.976, 2: 24.0, 3: 25.0, 4: 29.97, 6: 50.0, 7: 59.94}


def u8(b, o): return b[o]
def u16(b, o): return struct.unpack_from(">H", b, o)[0]
def u32(b, o): return struct.unpack_from(">I", b, o)[0]


def kind_of(coding_type: int) -> str:
    if coding_type in VIDEO_TYPES:
        return "video"
    if coding_type in AUDIO_TYPES:
        return "audio"
    if coding_type == PG_TYPE:
        return "pg"
    if coding_type == IG_TYPE:
        return "ig"
    if coding_type == TEXT_TYPE:
        return "text"
    return "other"


def codec_name(coding_type: int) -> str:
    return (VIDEO_TYPES.get(coding_type) or AUDIO_TYPES.get(coding_type)
            or {PG_TYPE: "PGS", IG_TYPE: "IG (menu)", TEXT_TYPE: "TextST"}.get(coding_type)
            or f"0x{coding_type:02X}")


# --------------------------------------------------------------------------- CLPI

@dataclass
class ClipStream:
    pid: int
    coding_type: int
    lang: str = ""
    fps: float | None = None
    height: int | None = None

    @property
    def kind(self): return kind_of(self.coding_type)

    @property
    def codec(self): return codec_name(self.coding_type)


@dataclass
class ClipInfo:
    path: str
    stc_count: int
    start: int  # presentation_start_time of first STC sequence (45 kHz)
    end: int
    streams: list[ClipStream]

    @property
    def duration(self): return (self.end - self.start) / TICKS


VIDEO_FORMAT_HEIGHT = {1: 480, 2: 576, 3: 480, 4: 1080, 5: 720, 6: 1080, 7: 576, 8: 2160}


def parse_clpi(path: str) -> ClipInfo:
    b = open(path, "rb").read()
    if b[:4] != b"HDMV":
        raise ValueError(f"{path}: not a CLPI file")
    seq_start, prog_start = u32(b, 8), u32(b, 12)

    o = seq_start + 4
    o += 1  # reserved
    n_atc = u8(b, o); o += 1
    stc_total, start, end = 0, None, None
    for _ in range(n_atc):
        o += 4  # SPN_ATC_start
        n_stc = u8(b, o); o += 1
        o += 1  # offset_STC_id
        for _ in range(n_stc):
            o += 2 + 4  # PCR_PID, SPN_STC_start
            ps, pe = u32(b, o), u32(b, o + 4); o += 8
            if start is None:
                start, end = ps, pe
            stc_total += 1

    streams = []
    o = prog_start + 4 + 1
    n_prog = u8(b, o); o += 1
    for _ in range(n_prog):
        o += 4 + 2  # SPN_program_sequence_start, program_map_PID
        n_st = u8(b, o); o += 1
        o += 1  # num_groups
        for _ in range(n_st):
            pid = u16(b, o); o += 2
            ln = u8(b, o)
            ci = b[o + 1:o + 1 + ln]
            o += 1 + ln
            ct = ci[0]
            st = ClipStream(pid, ct)
            k = kind_of(ct)
            if k == "video":
                st.fps = FPS_CODES.get(ci[1] & 0x0F)
                st.height = VIDEO_FORMAT_HEIGHT.get(ci[1] >> 4)
            elif k == "audio":
                st.lang = ci[2:5].decode("ascii", "replace")
            elif k in ("pg", "ig"):
                st.lang = ci[1:4].decode("ascii", "replace")
            elif k == "text":
                st.lang = ci[2:5].decode("ascii", "replace")
            streams.append(st)
    return ClipInfo(path, stc_total, start or 0, end or 0, streams)


# --------------------------------------------------------------------------- MPLS

@dataclass
class StnEntry:
    kind: str           # video/audio/pg/ig/sec_audio/sec_video
    stream_type: int    # 1 = main clip PID, 2/3/4 = sub path
    pid: int | None
    coding_type: int
    lang: str
    raw_off: int        # offset of stream_entry in file
    raw_len: int        # bytes of entry + attributes (+ extra data)


@dataclass
class PlayItem:
    off: int            # offset of length field
    length: int
    clip: str           # e.g. "00003"
    multi_angle: bool
    cc: int
    stc_id: int
    in_time: int
    out_time: int
    stn_off: int        # offset of STN length field
    counts: dict
    entries: list[StnEntry]

    @property
    def duration(self): return (self.out_time - self.in_time) / TICKS


@dataclass
class Mark:
    off: int
    mark_type: int
    item: int
    time: int


@dataclass
class Playlist:
    path: str
    data: bytearray
    pl_start: int
    mark_start: int
    ext_start: int
    items: list[PlayItem]
    n_subpaths: int
    marks: list[Mark] = field(default_factory=list)

    @property
    def name(self): return os.path.splitext(os.path.basename(self.path))[0]

    @property
    def duration(self): return sum(i.duration for i in self.items)

    def item_start(self, idx: int) -> float:
        """Playlist-timeline start (seconds) of play item idx."""
        return sum(i.duration for i in self.items[:idx])

    def chapters(self) -> list[float]:
        out = []
        for m in self.marks:
            if m.mark_type != 1 or m.item >= len(self.items):
                continue
            it = self.items[m.item]
            out.append(self.item_start(m.item) + (m.time - it.in_time) / TICKS)
        return sorted(set(round(t, 3) for t in out))


def _parse_stn(b, o):
    """Parse STN_table at offset o (length field). Returns counts, entries."""
    o0 = o
    o += 2 + 2  # length, reserved
    names = ["video", "audio", "pg", "ig", "sec_audio", "sec_video", "pip_pg"]
    counts = {n: b[o + i] for i, n in enumerate(names)}
    o += 7 + 5
    entries = []
    order = (["video"] * counts["video"] + ["audio"] * counts["audio"]
             + ["pg"] * (counts["pg"] + counts["pip_pg"]) + ["ig"] * counts["ig"]
             + ["sec_audio"] * counts["sec_audio"] + ["sec_video"] * counts["sec_video"])
    for kind in order:
        eo = o
        eln = b[o]
        stype = b[o + 1]
        pid = None
        if stype == 1:
            pid = u16(b, o + 2)
        elif stype in (2, 4):
            pid = u16(b, o + 4)
        elif stype == 3:
            pid = u16(b, o + 3)
        o += 1 + eln
        aln = b[o]
        ct = b[o + 1]
        k = kind_of(ct)
        lang = ""
        if k == "audio":
            lang = b[o + 3:o + 6].decode("ascii", "replace")
        elif k in ("pg", "ig"):
            lang = b[o + 2:o + 5].decode("ascii", "replace")
        elif k == "text":
            lang = b[o + 3:o + 6].decode("ascii", "replace")
        o += 1 + aln
        if kind == "sec_audio":
            n = b[o]; o += 2 + n + (n % 2)
        elif kind == "sec_video":
            na = b[o]; o += 2 + na + (na % 2)
            npg = b[o]; o += 2 + npg + (npg % 2)
        entries.append(StnEntry(kind, stype, pid, ct, lang, eo, o - eo))
    return counts, entries


def parse_mpls(path: str, data: bytes | None = None) -> Playlist:
    b = bytearray(data if data is not None else open(path, "rb").read())
    if b[:4] != b"MPLS":
        raise ValueError(f"{path}: not an MPLS file")
    pl_start, mark_start, ext_start = u32(b, 8), u32(b, 12), u32(b, 16)
    o = pl_start + 4 + 2
    n_items, n_sub = u16(b, o), u16(b, o + 2)
    o += 4
    items = []
    for _ in range(n_items):
        io = o
        ln = u16(b, o)
        clip = b[o + 2:o + 7].decode("ascii", "replace")
        flags = u16(b, o + 11)
        multi = bool(flags & 0x10)
        cc = flags & 0x0F
        stc = b[o + 13]
        tin, tout = u32(b, o + 14), u32(b, o + 18)
        p = o + 2 + 32
        if multi:
            n_ang = b[p]
            p += 2 + (n_ang - 1) * 10
        counts, entries = _parse_stn(b, p)
        items.append(PlayItem(io, ln, clip, multi, cc, stc, tin, tout, p, counts, entries))
        o += 2 + ln
    marks = []
    if mark_start:
        o = mark_start + 4
        n = u16(b, o); o += 2
        for _ in range(n):
            marks.append(Mark(o, b[o + 1], u16(b, o + 2), u32(b, o + 4)))
            o += 14
    return Playlist(path, b, pl_start, mark_start, ext_start, items, n_sub, marks)


def add_pg_stream(pl: Playlist, pid: int | dict[str, int], lang: str,
                  clips: set[str] | None = None) -> bytes:
    """Return MPLS bytes with an extra primary PG stream (main-path PID) appended
    after the existing primary PG streams in the STN table of every play item whose
    clip is in `clips` (None = all items). Items of other clips stay untouched, so
    stream numbering matches the disc's original authoring. `pid` may be a dict
    clip name -> PID when the stream has a different PID in each clip."""
    sel = [it for it in pl.items if clips is None or it.clip in clips]
    if any(it.counts["pip_pg"] for it in sel):
        raise ValueError("playlist uses PiP PG streams - unsupported")
    b = bytearray(pl.data)
    attrs = bytes([5, PG_TYPE]) + lang.encode("ascii")[:3].ljust(3, b" ") + bytes(1)
    add = 10 + len(attrs)
    # process items back to front so earlier offsets stay valid
    for it in reversed(sel):
        p = pid[it.clip] if isinstance(pid, dict) else pid
        blob = bytes([9, 1]) + struct.pack(">H", p) + bytes(6) + attrs
        n_before = it.counts["video"] + it.counts["audio"] + it.counts["pg"]
        if n_before:
            last = it.entries[n_before - 1]
            ins = last.raw_off + last.raw_len
        else:
            ins = it.stn_off + 2 + 2 + 7 + 5
        b[ins:ins] = blob
        struct.pack_into(">H", b, it.stn_off, u16(b, it.stn_off) + add)
        b[it.stn_off + 4 + 2] += 1  # num PG
        struct.pack_into(">H", b, it.off, u16(b, it.off) + add)
    total = add * len(sel)
    struct.pack_into(">I", b, pl.pl_start, u32(b, pl.pl_start) + total)
    if pl.mark_start:
        struct.pack_into(">I", b, 12, pl.mark_start + total)
    if pl.ext_start:
        struct.pack_into(">I", b, 16, pl.ext_start + total)
    return bytes(b)


def set_item_fields(data: bytes, pl: Playlist, idx: int, *, cc=None, stc_id=None,
                    in_time=None, out_time=None) -> bytes:
    """Patch fixed PlayItem fields. Offsets are taken from the ORIGINAL parse,
    so call this before add_pg_stream (or re-parse)."""
    b = bytearray(data)
    o = pl.items[idx].off
    if cc is not None:
        struct.pack_into(">H", b, o + 11, (u16(b, o + 11) & 0xFFF0) | cc)
    if stc_id is not None:
        b[o + 13] = stc_id
    if in_time is not None:
        struct.pack_into(">I", b, o + 14, in_time)
    if out_time is not None:
        struct.pack_into(">I", b, o + 18, out_time)
    return bytes(b)


def shift_marks(data: bytes, pl: Playlist, idx: int, delta: int) -> bytes:
    b = bytearray(data)
    for m in pl.marks:
        if m.item == idx:
            struct.pack_into(">I", b, m.off + 4, (m.time + delta) & 0xFFFFFFFF)
    return bytes(b)


def remap_pids(data: bytes, pl: Playlist, clips: set[str], mapping: dict[int, int]) -> bytes:
    """Rewrite main-path PIDs in STN entries of items whose clip is in `clips`."""
    b = bytearray(data)
    for it in pl.items:
        if it.clip not in clips:
            continue
        for e in it.entries:
            if e.stream_type == 1 and e.pid in mapping:
                struct.pack_into(">H", b, e.raw_off + 2, mapping[e.pid])
    return bytes(b)


# --------------------------------------------------------------------------- SUP

def read_sup(path: str) -> list[tuple[int, int, bytes]]:
    """Return list of (pts90k, dts90k, segment_bytes_without_header)."""
    b = open(path, "rb").read()
    out, o = [], 0
    while o + 13 <= len(b):
        if b[o:o + 2] != b"PG":
            raise ValueError(f"{path}: bad PGS segment at byte {o}")
        pts, dts = u32(b, o + 2), u32(b, o + 6)
        size = u16(b, o + 11)
        out.append((pts, dts, b[o + 10:o + 13 + size]))
        o += 13 + size
    return out


def display_sets(segs):
    """Group segments into display sets (each ends with END segment 0x80)."""
    sets, cur = [], []
    for s in segs:
        cur.append(s)
        if s[2][0] == 0x80:
            sets.append(cur); cur = []
    if cur:
        sets.append(cur)
    return sets


def write_sup(path: str, sets, shift90: int, t_from=None, t_to=None) -> int:
    """Write display sets whose PTS (after shift) lies in [t_from, t_to) (90 kHz,
    None = open). Returns number of display sets written."""
    n = 0
    with open(path, "wb") as f:
        for ds in sets:
            pts0 = ds[0][0] + shift90
            if pts0 < 0 or (t_from is not None and pts0 < t_from) or (t_to is not None and pts0 >= t_to):
                continue
            for pts, dts, seg in ds:
                np_ = max(0, pts + shift90) & 0xFFFFFFFF
                nd = max(0, dts + shift90) & 0xFFFFFFFF if dts else 0
                f.write(b"PG" + struct.pack(">II", np_, nd) + seg)
            n += 1
    return n


def write_sets(path: str, sets) -> int:
    """Write display sets as they are (timestamps already final)."""
    with open(path, "wb") as f:
        for ds in sets:
            for pts, dts, seg in ds:
                f.write(b"PG" + struct.pack(">II", max(0, pts) & 0xFFFFFFFF,
                                            max(0, dts) & 0xFFFFFFFF if dts else 0) + seg)
    return len(sets)


PCS, WDS, END = 0x16, 0x17, 0x80
EPOCH_START, ACQUISITION_POINT = 0x80, 0x40


def _pcs(ds):
    return next((s for s in ds if s[2][0] == PCS), None)


def ds_state(ds) -> int:
    """composition_state of the display set (0x80 epoch start, 0x40 acquisition
    point, 0x00 normal), -1 without a PCS."""
    p = _pcs(ds)
    return p[2][3 + 7] if p and len(p[2]) >= 3 + 11 else -1


def ds_shows(ds) -> bool:
    """True if the display set puts something on screen (PCS with objects)."""
    p = _pcs(ds)
    return bool(p and len(p[2]) >= 3 + 11 and p[2][3 + 10] > 0)


def retime_ds(ds, pts: int, epoch_start: bool = False):
    """Copy of a display set moved so that it starts at `pts` (90 kHz). With
    epoch_start the PCS is marked as an epoch start (only valid for display sets
    that carry all their objects and palettes: epoch starts / acquisition points)."""
    d = pts - ds[0][0]
    out = []
    for p, t, seg in ds:
        if epoch_start and seg[0] == PCS:
            seg = bytearray(seg)
            seg[3 + 7] = EPOCH_START
            seg = bytes(seg)
        out.append((p + d, t + d if t else 0, seg))
    return out


def clear_ds(template, pts: int):
    """A display set that clears the screen at `pts`, built from the PCS/WDS of a
    display set of the same stream."""
    p = _pcs(template)
    w = next((s for s in template if s[2][0] == WDS), None)
    pay = bytearray(p[2][3:3 + 11])
    pay[7], pay[8], pay[10] = 0x00, 0x00, 0  # normal state, no palette update, no objects
    out = [(pts, 0, bytes([PCS]) + struct.pack(">H", len(pay)) + bytes(pay))]
    if w:
        out.append((pts, 0, w[2]))
    out.append((pts, 0, bytes([END, 0, 0])))
    return out


def sup_span(sets) -> tuple[float, float]:
    if not sets:
        return 0.0, 0.0
    return sets[0][0][0] / 90000, sets[-1][0][0] / 90000


# --------------------------------------------------------------------------- M2TS sampling

def sample_pid_bytes(path: str, samples: int = 48, chunk_packets: int = 4096) -> dict[int, int]:
    """Estimate bytes per PID by sampling evenly spaced chunks of 192-byte packets."""
    size = os.path.getsize(path)
    n_pkts = size // 192
    counts: dict[int, int] = {}
    total = 0
    with open(path, "rb") as f:
        if n_pkts <= samples * chunk_packets:
            positions = [0]
            chunk_packets = n_pkts
        else:
            step = (n_pkts - chunk_packets) / (samples - 1)
            positions = [int(i * step) for i in range(samples)]
        for p in positions:
            f.seek(p * 192)
            buf = f.read(chunk_packets * 192)
            for o in range(0, len(buf) - 191, 192):
                if buf[o + 4] != 0x47:
                    continue
                pid = ((buf[o + 5] & 0x1F) << 8) | buf[o + 6]
                counts[pid] = counts.get(pid, 0) + 1
                total += 1
    if not total:
        return {}
    return {pid: int(c / total * size) for pid, c in counts.items()}
