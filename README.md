# BDSubInject

[![Latest release](https://img.shields.io/github/v/release/mkaflowski/BDSubInject)](https://github.com/mkaflowski/BDSubInject/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/mkaflowski/BDSubInject/total)](https://github.com/mkaflowski/BDSubInject/releases)

Add your own subtitles (PGS `.sup` or `.srt`) to the main movie of a Blu-ray backup, then build an ISO or burn a disc. If you want, the **original menus and extras stay intact**.

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
 📀  BDSubInject – Blu-ray subtitles → ISO / disc
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

## Why

Usually you have two options for this:
- **Re-author a movie-only disc** (tsMuxeR, MultiAVCHD), which loses the menus.
- **Hand-edit MPLS/CLPI files** in BDEdit, which is easy to get wrong.

BDSubInject automates both paths.

## Features

- **Finds the movie playlist** automatically. Playlists are ranked by size, chapter count and bitrate, with audio and subtitle languages shown.
- **Accepts `.sup` or `.srt`.** SRT files are converted to Blu-ray SUP through Subtitle Edit with a configurable style:
  - font, outline, colour and shadow;
  - fixes gaps between subtitles that are too short (some players drop or flicker on back-to-back subtitles);
  - **automatic bottom margin**: detects letterbox bars with ffmpeg `cropdetect` and puts subtitles inside the picture, just above the bar.
- **Subtitle sync on its own** (`SyncSubs.bat`), for any movie file: see [Subtitle sync only](#subtitle-sync-only-syncsubsbat).
- **Automatic sync to the disc's own subtitles.** One of the disc's PGS tracks (e.g. the English one) is extracted and used as a timing reference. The track with the closest subtitle count is suggested.
  - SRT files are synchronised with [alass](https://github.com/kaegi/alass), which also handles shifts in the middle of the film. Without alass, a constant offset is computed and applied.
  - SUP files get a constant offset.
  - The match is shown before and after (share of subtitles starting within 0.3 s of the reference). If the sync would make it worse, the original timing is kept.
- **Manual timing options** for files you don't sync: timed to the whole playlist (MakeMKV/mkv) or to the bare `.m2ts`, plus an optional offset in ms.
- **Size estimate** for every variant, showing whether it fits a BD-25, BD-50 or BD-100. Option A is highlighted when the movie alone fits a single-layer disc.
- **Two variants:**
  - **A – movie only (no menus):** tsMuxeR writes an ISO directly. You can drop audio or subtitle tracks, or keep only the DTS core of DTS-HD MA / the AC3 core of TrueHD, to fit a smaller disc. Chapters are kept, and the new subtitles can be the first subtitle track.
  - **B – whole disc with original menus:** see [How variant B works](#how-variant-b-works).
- **Seamless branching (experimental):** discs with several cuts (e.g. theatrical and extended) built from shared clips. Each cut gets its own subtitle file, and every clip gets its part of it. See [Seamless branching](#seamless-branching-experimental).
- **ISO via ImgBurn (UDF 2.50)** and optional burning with verification, at a chosen write speed. In variant B the folder can also be burned straight to a disc, without making an ISO first.

## Tested with

Backups made with **MakeMKV** ("Backup" mode, decrypted full disc structure with `BDMV`). Other decrypted full-disc backups should work too, but they haven't been tested.

## Requirements

- Windows, Python 3.9+ (no extra packages)
- [tsMuxeR](https://github.com/justdan96/tsMuxer) – required
- [ImgBurn](https://www.imgburn.com/) – ISO for variant B, burning
- [Subtitle Edit](https://github.com/SubtitleEdit/subtitleedit) – SRT → SUP conversion
- [ffmpeg](https://ffmpeg.org/) – automatic bottom margin (black bar detection)
- [alass](https://github.com/kaegi/alass) (`alass-cli.exe`) – SRT synchronisation; optional, without it a constant offset is used. It is also bundled with [AutoSubSync](https://github.com/denizsafak/AutoSubSync) in `_internal/resources/alass-bin`.

## Setup

```
copy config.example.json config.json
```

Edit the tool paths in `config.json` if yours differ. `default_language` is the subtitle language offered by default (ISO 639-2, e.g. `pol`, `eng`, `ger`). `burn_speed` is the default write speed offered when burning (e.g. `2x`, `4x`, `MAX`; default `4x` – slower is safer for dual-layer discs). A path that doesn't exist falls back to the standard install locations and `PATH`. `config.json` is ignored by git; without it, `config.example.json` is used.

## Usage

Drag the backup folder (the one containing `BDMV`) onto `BDSubInject.bat`, or run:

```
python bdsubinject.py "D:\Blurays\backup\MOVIE TITLE"
```

The program asks, step by step:

1. **Movie playlist.** The suggested one is marked with ⭐.
2. **Subtitle file(s).** `.sup` or `.srt`. For each file:
   - **"Sync the timing to a subtitle track from the disc?"** (default yes). The first time, the disc's subtitle tracks are extracted, which reads the whole movie file and takes a few minutes. Then you pick the reference track.
   - Language code (ISO 639-2, default from `default_language`).

   You can add several files.
3. **Timing.** Asked only for files that were not synchronised: whole playlist or the bare `.m2ts`. After that, an extra shift in ms.
4. **Variant A or B**, with sizes and disc fit.
5. **Output paths and what to do with the result.** Variant B: burn the folder straight to a disc (default when a burner is found; no ISO, saves disc-size space and time, and you can test the folder in a player before burning starts), make an ISO, or keep just the folder. Burning asks for the write speed (default from `burn_speed`).

Turn the new subtitles on with the remote's Subtitle button. In variant B the original disc menu doesn't list them.

## Subtitle sync only (`SyncSubs.bat`)

Just fixes the timing of a subtitle file. Nothing is muxed and no disc is built. Run `SyncSubs.bat` (or drag a movie file onto it), or:

```
python syncsubs.py "D:\Movies\Movie.mkv"
```

It asks for:

1. **The movie file:** `.mkv`, `.m2ts`, `.mp4` and so on. For a Blu-ray folder, its largest `.m2ts` is used.
2. **The subtitle file to sync:** `.srt` or `.sup`.
3. **The timing reference:**
   - **a subtitle track from the movie** (PGS or text). The track with the closest subtitle count is suggested. ffmpeg extracts the tracks in one pass over the file.
   - **the movie's audio**, which needs alass. Works when the movie has no subtitles at all, but is slower. By default the whole file gets one shift, because split detection against audio can go wrong. Allow different shifts only for subtitles made for a different cut.

SRT files are synchronised with alass (constant offset without it). For `.sup` files, the same is done on their on-screen intervals and every display set is moved accordingly, so shifts in the middle of the film are handled too. The result is saved next to the original as `*.synced.srt` / `*.synced.sup`. Needs ffmpeg (with `ffprobe` next to it).

## Subtitle style (`sup_style`)

| key | meaning |
|---|---|
| `use_subtitle_edit_settings` | `true` = ignore everything below and use what is saved in Subtitle Edit's Blu-ray SUP export dialog |
| `font`, `size`, `bold` | font (size for 1080p; doubled for 2160p) |
| `border` | outline width, same as "Normal, width=N" in Subtitle Edit |
| `color`, `border_color` | text and outline/shadow colour (`#RRGGBB`) |
| `shadow`, `shadow_alpha` | shadow width and opacity (0–255) |
| `bottom_margin_pct` | bottom margin in % of the frame, or `"auto"` (asks, default yes: detect black bars and place subtitles just above them) |
| `auto_margin_pct` | with auto: distance above the picture's bottom edge, in % of the picture height |
| `line_height` | `"auto"` (≈ 0.95 × size) or a number |
| `min_gap_ms` | minimum gap between subtitles; earlier ones are shortened (0 = off) |

During conversion the program writes these values into Subtitle Edit's `Settings.xml` and restores the original file afterwards; a backup copy is kept in the work folder. Subtitle Edit must be closed meanwhile, otherwise it would overwrite the settings on exit.

## How variant B works

1. The main clip is remuxed with tsMuxeR using `--start-time` equal to the original clip's presentation start and `--m2tsOffset` equal to its number. Timestamps, PIDs and the file name therefore stay the same.
2. The new `.clpi` comes from tsMuxeR. In every playlist that uses the clip, a PG entry is appended to the STN table of the play items referencing it. `BDMV/BACKUP` gets the same changes.
3. All other files are hard-linked into the output folder (or copied when it is on another drive), so the original backup is never modified.

The remux is written to a temp folder next to the output folder, so the new clip is moved into place instead of being copied across drives. Free space is checked on every drive that is used. Temp folders are deleted at the end, also after an error or Ctrl+C, and a leftover from a killed run is removed on the next run.

Variant B is refused when the main clip has something tsMuxeR can't carry over (an interactive-graphics menu stream inside the main clip, TextST, MVC/3D), several STC sequences, multi-angle, or PiP subtitles. Pop-up menus stored in a separate clip are fine.

## Seamless branching (experimental)

Some discs store several cuts of the film (theatrical, extended, director's cut) as playlists that share most of their clips. Only the scenes that differ are separate clips. When the chosen playlist plays more than a minute outside its main clip, or other playlists use the same clips, BDSubInject offers branching mode (variant B only):

1. You choose which playlists (cuts) get subtitles and give one subtitle file per cut and language. Each file is timed to its whole playlist, as ripped by MakeMKV.
2. Every PlayItem gets its part of its cut's subtitles, moved from the playlist timeline onto the clip timeline using the PlayItem IN/OUT times. A clip played by several cuts (a shared scene) takes its subtitles from the first cut that plays it. If another cut's file has a different number of subtitles there, you get a warning.
3. A subtitle still on screen when a clip ends is cleared at the end of that clip and shown again at the start of the next one. Each clip's subtitle stream works on its own.
4. Every clip is remuxed with the new streams, as in normal variant B. The PG entry is added to the STN table of every PlayItem of every playlist that plays those clips, so the stream number stays the same across clip changes.

Tested on a synthetic disc: a film split into five clips, with an "extended" and a "theatrical" playlist sharing three of them, one of them only partly. Not tested on a commercial branching disc yet. Check the clip changes in a player before burning: remuxing every clip separately could in theory upset seamless transitions (connection condition 5/6) on some players.

## Files

| file | purpose |
|---|---|
| `bdsubinject.py` | the interactive program |
| `bdfmt.py` | MPLS/CLPI parsing and patching, SUP (PGS) reading/writing, per-PID size estimation by sampling TS packets |
| `subsync.py` | subtitle synchronisation: SRT reading/writing, PGS timing, offset estimation, alass call |
| `BDSubInject.bat` | drag-and-drop launcher |
| `syncsubs.py`, `SyncSubs.bat` | subtitle sync only, against a movie file |
| `config.example.json` | example configuration |

## Environment variables

- `NO_COLOR=1` – disable colours; `FORCE_COLOR=1` – force them (e.g. when output is redirected)
- `BDSUBINJECT_TEST_CUT=90s` – testing: remux only the first 90 s
- `BDSUBINJECT_KEEP_TEMP=1` – testing: keep the work folder (converted and per-clip SUP files, tsMuxeR meta files)
