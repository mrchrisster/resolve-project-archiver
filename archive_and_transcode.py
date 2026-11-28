#!/usr/bin/env python3

"""
archive_and_transcode.py

Archives a video project by:
  1. Copying non-media assets (excluding video/raw files) into <Project>-archive (an existing <Project>-265 folder from older versions is reused).
  2. Transcoding each media file (video/raw) via DaVinci Resolve to 10-bit AV1 (NVIDIA NVENC,
     constant QP 60; QP 80 for H.264/H.265 camera files) in an MP4 container, placing the output alongside the assets in the same
     archive folder, preserving folder structure. On macOS it uses 10-bit H.265 instead.

This version uses a robust, documentation-based method for handling drop-frame timecode by
setting the timeline frame rate correctly (e.g., "59.94 DF") during creation, all within a
single Resolve project.

Supports resuming interrupted transfers (skips existing good files, re-renders corrupted ones),
and runs a post-render integrity check using PyAV (or FFmpeg CLI fallback).

Built to run unattended: renders that stop progressing are cancelled, a Resolve crash triggers
one reconnect attempt, a full destination disk or a run of failures stops the batch cleanly,
and a watchdog ends the run if Resolve stops answering altogether. Everything printed is also
written to a log file in the archive folder. Re-running resumes where it stopped.
"""

import json
import os
import sys
import shutil
import argparse
import subprocess
import threading
import time
import platform
from datetime import datetime
from pathlib import Path

# Emoji output must not crash the script when the console or a redirected log isn't UTF-8
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

# Optional: PyAV integrity check
try:
    import av
    HAVE_PYAV = True
except ImportError:
    HAVE_PYAV = False
    print("⚠️ PyAV not installed; using FFmpeg CLI for integrity checks.")

IS_MAC = platform.system() == "Darwin"
IS_WIN = platform.system() == "Windows"

# Templates, presets and grades live next to this script
SCRIPT_DIR = Path(__file__).resolve().parent

# --- USER CONFIGURATION ---
# Update these paths to match your system configuration.
if IS_MAC:
    RESOLVE_PY_MODULE = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules"
    DRP_PATH          = str(SCRIPT_DIR / "Project_Archiver.drp")
    PRESET_XML_PATH   = str(SCRIPT_DIR / "Archive_H265_10bit_mac.xml")
    CAMERA_PRESET_XML_PATH = PRESET_XML_PATH
    drx_file          = str(SCRIPT_DIR / "rawfix.drx")
    # H.265 via Apple's encoder; Main10 keeps it 10-bit
    ENCODING_PROFILE  = "Main10"
    EXPECTED_OUTPUT   = ("hevc", "yuv420p10le")
elif IS_WIN:
    RESOLVE_PY_MODULE = r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting\Modules"
    RESOLVE_DLL_PATH  = r"C:\Program Files\Blackmagic Design\DaVinci Resolve"
    DRP_PATH          = str(SCRIPT_DIR / "Project_Archiver.drp")
    # AV1 10-bit on NVENC, constant QP 60 (chosen from codec tests on an RTX 5070 Ti, Resolve 21)
    PRESET_XML_PATH   = str(SCRIPT_DIR / "Archive_AV1_QP60.xml")
    # Footage already compressed by the camera (H.264/H.265) gets QP 80: at QP 60 AV1 copies it
    # almost bit for bit and barely saves space. QP 80 is 1.6-5x smaller (drone tests, VMAF 98-99.9).
    CAMERA_PRESET_XML_PATH = str(SCRIPT_DIR / "Archive_AV1_QP80.xml")
    drx_file          = str(SCRIPT_DIR / "rawfix.drx")
    # Resolve's preset files don't store AV1's bit depth: without Main10 the output is 8-bit
    ENCODING_PROFILE  = "Main10"
    EXPECTED_OUTPUT   = ("av1", "yuv420p10le")
else:
    sys.exit("❌ Unsupported OS")
# --- END USER CONFIGURATION ---


PROJECT_NAME = "Project_Archiver"
PRESET_NAME = Path(PRESET_XML_PATH).stem
CAMERA_PRESET_NAME = Path(CAMERA_PRESET_XML_PATH).stem
# Source codecs (as ffprobe names them) that get the camera preset
CAMERA_CODECS = {"h264", "hevc"}

# Folder names to skip entirely (case-insensitive)
EXCLUDE_DIRS = ["Exports", "Proxies", "_Proxies", "ProxyMedia", "Proxy", "RenderCache", ".AppleDouble"]   # _Proxies/ProxyMedia: Resolve-generated proxies; RenderCache: Resolve cache, regenerable; .AppleDouble: macOS metadata stubs named like the real files
# Any file whose name contains one of these is skipped (case-insensitive)
EXCLUDE_FILE_PATTERNS = ["_proxy"]
# Cache files editing apps rebuild on their own (Premiere's audio waveform peak files), left out of the archive
EXCLUDE_EXTS = {".pkf"}
# Camera-compressed formats (H.264/H.265 MP4/MOV) are transcoded last, after RAW and MXF
LATE_EXTS = (".mp4", ".mov", ".avi")
# Metadata files that only describe the original camera clip. They are left out of the
# archive when they share a name with a clip in the same folder (e.g. A001.XML next to A001.MXF).
# Anything else with the same name (a .wav, a .png) is still copied.
SIDECAR_EXTS = {".xml", ".xmp", ".thm", ".lrv", ".cpf", ".cif", ".smi", ".bim", ".ppn", ".rmd"}
# Pixel formats that carry an alpha channel. MP4 would drop it, so these clips are encoded by
# ffmpeg to ProRes 4444 (keeps alpha; Resolve and Premiere both read it) instead of going through Resolve.
ALPHA_PIX_FMT_PREFIXES = ("yuva", "rgba", "bgra", "argb", "abgr", "gbrap", "ya8", "ya16", "rgba64", "bgra64")
ALPHA_PRESET_NAME   = "ProRes4444_alpha"   # recorded in _archive_presets.json
ALPHA_PRORES_QSCALE = 9                    # lighter than ProRes' default; ~35% smaller on graphics, visually clean

# --- Stall and failure limits ---
RENDER_STALL_MINUTES     = 15    # cancel a render whose progress hasn't moved for this long
WATCHDOG_MINUTES         = 45    # end the run if the script itself makes no progress for this long
PROBE_TIMEOUT_SECONDS    = 120   # ffprobe / ffmpeg checks
MIN_FREE_GB              = 10    # stop before the destination disk fills up
MAX_CONSECUTIVE_FAILURES = 5     # several failures in a row usually means Resolve, the GPU or the disk is stuck
DURATION_TOLERANCE_SEC   = 1.0   # rendered file may differ from the source by this much
KEEP_ORIGINAL_MIN_SAVING = 0.25  # keep the original unless the render is at least this much smaller (0.25 = 25%)


class AbortRun(Exception):
    """A problem that affects every remaining clip: stop the batch instead of failing each clip."""


# ---------- progress heartbeat and watchdog ----------

_last_beat = time.monotonic()

def beat():
    """Called wherever the script makes progress; the watchdog fires when this stops."""
    global _last_beat
    _last_beat = time.monotonic()

def start_watchdog(on_timeout):
    """
    Resolve can hang inside an API call (a modal dialog, a stuck decoder), and Python cannot
    interrupt that call. The watchdog notices the silence, reports what finished, and exits so
    the run can be restarted; completed clips are skipped on the next run.
    """
    stop = threading.Event()

    def watch():
        while not stop.wait(30):
            idle = time.monotonic() - _last_beat
            if idle > WATCHDOG_MINUTES * 60:
                print(f"\n⏰ WATCHDOG: no progress for {idle / 60:.0f} minutes. Resolve appears to be hung "
                      f"(check it for an open dialog). Ending the run; re-run to resume.")
                try:
                    on_timeout()
                finally:
                    sys.stdout.flush()
                    os._exit(3)

    threading.Thread(target=watch, daemon=True, name="watchdog").start()
    return stop


class Tee:
    """Sends everything printed to the console and to the log file."""
    def __init__(self, stream, log_file):
        self.stream, self.log_file = stream, log_file
    def write(self, text):
        self.stream.write(text)
        try:
            self.log_file.write(text)
        except ValueError:
            pass
        return len(text)
    def flush(self):
        self.stream.flush()
        try:
            self.log_file.flush()
        except ValueError:
            pass
    def isatty(self):
        return self.stream.isatty()


# ---------- Resolve connection ----------

def connect_to_resolve():
    """Attach to an already-running DaVinci Resolve."""
    if RESOLVE_PY_MODULE not in sys.path:
        sys.path.insert(0, RESOLVE_PY_MODULE)
    if IS_WIN and os.path.isdir(RESOLVE_DLL_PATH):
        os.add_dll_directory(RESOLVE_DLL_PATH)
    try:
        import DaVinciResolveScript as dvr
    except Exception as e:
        print(f"❌ Could not import DaVinciResolveScript: {e}")
        return None, None
    print("⏳ Connecting to Resolve scripting API...", end="", flush=True)
    resolve = None
    for _ in range(30):
        beat()
        resolve = dvr.scriptapp("Resolve")
        if resolve: break
        print(".", end="", flush=True)
        time.sleep(1)
    print()
    if not resolve:
        print("❌ DaVinci Resolve doesn’t appear to be running.")
        return None, None
    print("✅ Connected to DaVinci Resolve.")
    return resolve, resolve.GetProjectManager()

def resolve_alive(resolve) -> bool:
    """False once Resolve has quit or crashed (API calls then return None)."""
    try:
        return bool(resolve and resolve.GetProductName())
    except Exception:
        return False

def load_or_import_project(resolve, pm):
    """Loads the specified project, importing it from a .drp if necessary."""
    project_list = pm.GetProjectListInCurrentFolder() or []
    if PROJECT_NAME not in project_list:
        print(f"📦 Importing project '{PROJECT_NAME}' from: {DRP_PATH}")
        if not os.path.isfile(DRP_PATH) or not pm.ImportProject(DRP_PATH, PROJECT_NAME):
            print(f"❌ Failed to import .drp at {DRP_PATH}")
            return None

    if not pm.LoadProject(PROJECT_NAME):
        print(f"❌ Failed to load project '{PROJECT_NAME}'")
        return None
    project = pm.GetCurrentProject()
    print(f"✅ Loaded project: {project.GetName()}")

    resolve.OpenPage("deliver")
    time.sleep(1)

    for name, xml_path in dict.fromkeys([(PRESET_NAME, PRESET_XML_PATH), (CAMERA_PRESET_NAME, CAMERA_PRESET_XML_PATH)]):
        if name in (project.GetRenderPresetList() or []):
            project.DeleteRenderPreset(name)
            print(f"🗑️ Deleted existing preset '{name}' to ensure freshness.")

        if not os.path.isfile(xml_path) or not resolve.ImportRenderPreset(xml_path):
            print(f"❌ Could not import render preset from {xml_path}")
            return None
        print(f"✅ Imported render preset '{name}'")

        # Rendering with the wrong settings (e.g. uncompressed) would quietly fill the disk
        if not project.LoadRenderPreset(name):
            print(f"❌ Could not load render preset '{name}'")
            return None
        fmt = project.GetCurrentRenderFormatAndCodec() or {}
        if str(fmt.get("format", "")).lower() != "mp4":
            print(f"❌ Render preset '{name}' gives format {fmt.get('format')!r} / codec {fmt.get('codec')!r}, expected mp4.")
            return None
        if not project.SetRenderSettings({"EncodingProfile": ENCODING_PROFILE}):
            print(f"❌ Resolve rejected encoding profile '{ENCODING_PROFILE}' for preset '{name}'.")
            return None
        # Resolve reports an empty codec name for AV1, so the first render's output is checked instead
        print(f"✅ Render format: {fmt.get('format')} / {fmt.get('codec') or name}, profile {ENCODING_PROFILE}")
    return project

def select_folder_dialog(prompt: str) -> Path:
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk(); root.withdraw()
        path = filedialog.askdirectory(title=prompt)
        if not path: sys.exit("Cancelled.")
        return Path(path)
    except ImportError:
        return Path(input(f"{prompt}: ").strip())


# ---------- files ----------

def format_size(n_bytes: float) -> str:
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if abs(n_bytes) < 1024.0 or unit == "TB":
            return f"{n_bytes:,.2f} {unit}"
        n_bytes /= 1024.0

def gather_files(src: Path, video_exts, raw_exts, copy_dirs=()):
    """Returns (non_media, media, raw_skipped, unreadable_dirs) for everything under src.
    Video files inside a folder named in copy_dirs (at any depth) count as non-media: copied as-is."""
    vset = {e.lower() for e in video_exts}
    copyset = {d.lower() for d in copy_dirs}
    skipset = {e.lower() for e in raw_exts}
    excluded_dirs = {d.lower() for d in EXCLUDE_DIRS}
    patterns = [pat.lower() for pat in EXCLUDE_FILE_PATTERNS]
    non_media, media, raw_skipped, unreadable = [], [], [], []

    def on_error(err):
        # os.walk silently skips folders it can't read unless told otherwise
        unreadable.append(f"{err.filename}: {err.strerror}")
        print(f"⚠️ Cannot read folder {err.filename}: {err.strerror}")

    for root, dirs, files in os.walk(src, onerror=on_error):
        beat()
        dirs[:] = [d for d in dirs if d.lower() not in excluded_dirs]
        copy_as_is = any(part.lower() in copyset for part in Path(root).relative_to(src).parts)
        for f in files:
            p = Path(root) / f
            suffix = p.suffix.lower()
            if f.startswith("._") or f == ".DS_Store" or suffix in EXCLUDE_EXTS or any(pat in p.stem.lower() for pat in patterns):
                continue
            if suffix in skipset:
                raw_skipped.append(p)
            elif suffix in vset and not copy_as_is:
                media.append(p)
            else:
                non_media.append(p)
    return non_media, media, raw_skipped, unreadable

def plan_outputs(media, src: Path, archive_root: Path):
    """
    Maps each source clip to its archive .mp4 path. Clips that would land on the same
    name (clip.mov + clip.mp4 in one folder) keep their source extension in the name
    (clip_mov.mp4, clip_mp4.mp4) so neither overwrites or masks the other.
    """
    by_target = {}
    for clip in media:
        key = (clip.parent, clip.stem.lower())
        by_target.setdefault(key, []).append(clip)

    outputs = {}
    for clips in by_target.values():
        for clip in clips:
            rel = clip.relative_to(src)
            if len(clips) == 1:
                name = f"{clip.stem}.mp4"
            else:
                name = f"{clip.stem}_{clip.suffix.lstrip('.').lower()}.mp4"
            outputs[clip] = archive_root / rel.parent / name
        if len(clips) > 1:
            names = ", ".join(c.name for c in clips)
            print(f"🔀 Same-name clips in {clips[0].parent.relative_to(src)}: {names} -> keeping extension in output names")
    return outputs

def is_copy_of(copy: Path, original: Path) -> bool:
    """True when copy is a finished copy of original (copy_file keeps size and modified time)."""
    try:
        c, o = copy.stat(), original.stat()
    except OSError:
        return False
    return c.st_size == o.st_size and int(c.st_mtime) == int(o.st_mtime)

def keep_original_if_little_saved(clip_path: Path, out_file: Path, copy_dest: Path) -> bool:
    """
    Already-compressed footage (drone H.264 and the like) can come out of AV1 no smaller, or bigger.
    Then the original is the better archive copy: same size or smaller, and no generation loss.
    Replaces the render with the original and returns True, or leaves it and returns False.
    """
    if is_copy_of(copy_dest, clip_path):
        return True     # done on an earlier run
    src_size, out_size = clip_path.stat().st_size, out_file.stat().st_size
    if out_size < src_size * (1 - KEEP_ORIGINAL_MIN_SAVING):
        return False
    change = 1 - out_size / src_size
    how = f"only {change:.0%} smaller" if change > 0 else f"{-change:.0%} bigger" if change < 0 else "no smaller"
    print(f"📦 Render is {format_size(out_size)} vs {format_size(src_size)} original ({how}); keeping the original instead.")
    copy_dest.parent.mkdir(parents=True, exist_ok=True)
    copy_file(clip_path, copy_dest)
    # On Windows clip.MP4 and clip.mp4 are the same file, and the copy has already replaced the render
    if os.path.normcase(str(out_file)) != os.path.normcase(str(copy_dest)):
        out_file.unlink(missing_ok=True)
    return True

def preset_for(clip_path: Path) -> str:
    """The camera preset for long-GOP H.264/H.265 (drones, phones, Canon C200 MXF), the main preset for everything else.
    Intra-frame H.264 (e.g. Canon XF-AVC Intra, profile "High 4:2:2 Intra") is high-bitrate and compresses well
    at the main preset, so it stays there."""
    if CAMERA_PRESET_NAME == PRESET_NAME:
        return PRESET_NAME
    p = run_probe(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=codec_name,profile',
                   '-of', 'default=noprint_wrappers=1:nokey=1', str(clip_path)])
    if not p or p.returncode != 0:
        return PRESET_NAME
    lines = p.stdout.strip().splitlines()
    codec = lines[0].strip().lower() if lines else ""
    profile = lines[1].strip().lower() if len(lines) > 1 else ""
    if codec in CAMERA_CODECS and "intra" not in profile:
        return CAMERA_PRESET_NAME
    return PRESET_NAME

def load_preset_log(path: Path) -> dict:
    """Which preset made each archived clip (source path relative to the project -> preset name)."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}

def save_preset_log(path: Path, log: dict):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(log, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)

def ensure_free_space(folder: Path, needed_bytes: int):
    """Raises AbortRun when the destination can't take needed_bytes plus a safety margin."""
    free = shutil.disk_usage(folder).free
    if free < needed_bytes + MIN_FREE_GB * 1024**3:
        raise AbortRun(f"Destination is nearly full: {format_size(free)} free, "
                       f"need about {format_size(needed_bytes)} plus {MIN_FREE_GB} GB margin.")

def copy_file(src_file: Path, dest_file: Path):
    """
    Copies via a .part file and renames at the end, so an interrupted copy never looks complete.
    Beats the watchdog while copying large files.
    """
    ensure_free_space(dest_file.parent, src_file.stat().st_size)
    tmp = dest_file.with_name(dest_file.name + ".part")
    try:
        with open(src_file, "rb") as fin, open(tmp, "wb") as fout:
            while chunk := fin.read(16 * 1024 * 1024):
                fout.write(chunk)
                beat()
        shutil.copystat(src_file, tmp)
        os.replace(tmp, dest_file)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

def encode_prores_alpha(clip_path: Path, out_file: Path, copy_dest: Path) -> str:
    """
    Encodes a clip with an alpha channel to ProRes 4444 with ffmpeg, keeping alpha, audio and timecode.
    Returns 'rendered', 'kept' (the original was not 25% bigger, so it was copied instead) or 'failed'.
    """
    ensure_free_space(out_file.parent, clip_path.stat().st_size)
    tmp = out_file.with_name(out_file.stem + ".part.mov")
    cmd = ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(clip_path),
           '-map', '0:v:0', '-map', '0:a?', '-map_metadata', '0',
           '-c:v', 'prores_ks', '-profile:v', '4444', '-qscale:v', str(ALPHA_PRORES_QSCALE),
           '-pix_fmt', 'yuva444p10le', '-c:a', 'pcm_s24le', str(tmp)]
    print(f"🫥 Alpha channel: encoding ProRes 4444 with ffmpeg -> {out_file.name}")
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace")
    except FileNotFoundError:
        print("❌ ffmpeg not found; cannot keep the alpha channel.")
        return 'failed'
    while proc.poll() is None:
        beat()
        time.sleep(2)
    err = proc.stderr.read().strip() if proc.stderr else ""
    if proc.returncode != 0 or not tmp.exists():
        print(f"❌ ffmpeg failed: {err[-500:]}")
        tmp.unlink(missing_ok=True)
        return 'failed'
    src_dur, out_dur = get_duration_seconds(clip_path), get_duration_seconds(tmp)
    if src_dur and out_dur and abs(src_dur - out_dur) > DURATION_TOLERANCE_SEC:
        print(f"❌ ProRes output is {out_dur:.1f}s but the source is {src_dur:.1f}s; deleting it.")
        tmp.unlink(missing_ok=True)
        return 'failed'
    os.replace(tmp, out_file)
    print(f"✅ ProRes 4444 written: {format_size(out_file.stat().st_size)} (source {format_size(clip_path.stat().st_size)})")
    if keep_original_if_little_saved(clip_path, out_file, copy_dest):
        return 'kept'
    return 'rendered'


# ---------- probing ----------

def run_probe(cmd):
    """Runs ffprobe/ffmpeg with a timeout so a bad or offline file can't hang the run."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=PROBE_TIMEOUT_SECONDS)
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired:
        print(f"⚠️ {cmd[0]} timed out after {PROBE_TIMEOUT_SECONDS}s")
        return None

def source_has_alpha(path: Path) -> bool:
    """True when ffprobe reports an alpha pixel format. False if unknown or ffprobe is missing."""
    p = run_probe(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=pix_fmt',
                   '-of', 'default=noprint_wrappers=1:nokey=1', str(path)])
    if not p or p.returncode != 0:
        return False
    return p.stdout.strip().lower().startswith(ALPHA_PIX_FMT_PREFIXES)

def is_readable(path: Path) -> bool:
    if not path.exists() or path.stat().st_size == 0: return False
    if HAVE_PYAV:
        try:
            with av.open(str(path), timeout=PROBE_TIMEOUT_SECONDS) as container:
                for frame in container.decode(video=0): break
            return True
        except Exception: return False
    p = run_probe(['ffmpeg', '-v', 'error', '-i', str(path), '-t', '1', '-f', 'null', '-'])
    return bool(p) and p.returncode == 0

def get_timecode_from_mp4(mp4_path):
    p = run_probe(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream_tags=timecode',
                   '-of', 'default=noprint_wrappers=1:nokey=1', str(mp4_path)])
    return (p.stdout.strip() or None) if p and p.returncode == 0 else None

def get_video_format(path):
    """(codec_name, pix_fmt) of the first video stream, or None if ffprobe can't tell."""
    p = run_probe(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=codec_name,pix_fmt',
                   '-of', 'default=noprint_wrappers=1:nokey=1', str(path)])
    if not p or p.returncode != 0:
        return None
    parts = p.stdout.split()
    return (parts[0], parts[1]) if len(parts) >= 2 else None

def get_audio_layout(path):
    """Channel count of each audio stream, e.g. [1, 1, 1, 1] for four mono tracks; None if unknown."""
    p = run_probe(['ffprobe', '-v', 'error', '-select_streams', 'a', '-show_entries', 'stream=channels',
                   '-of', 'default=noprint_wrappers=1:nokey=1', str(path)])
    if not p or p.returncode != 0:
        return None
    try:
        return [int(x) for x in p.stdout.split()]
    except ValueError:
        return None

def expected_audio_layout(channels):
    """What the archive should contain: one mono track per source channel.
    The preset renders each channel to its own track, so a stereo source comes out as two mono tracks."""
    return [1] * max(channels, 0)

def get_duration_seconds(path):
    p = run_probe(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                   '-of', 'default=noprint_wrappers=1:nokey=1', str(path)])
    try:
        return float(p.stdout.strip()) if p and p.returncode == 0 else None
    except ValueError:
        return None


# ---------- Resolve clip handling ----------

def get_audio_info(clip):
    """Polls clip properties to get audio channel information."""
    for _ in range(20):
        beat()
        props = clip.GetClipProperty()
        ch = props.get("Audio Channels") or props.get("Audio Ch")
        if ch not in [None, "", "0"]:
            break
        time.sleep(0.25)

    props = clip.GetClipProperty()
    raw = props.get("Audio Channels") or props.get("Audio Ch")
    try:
        channels = int(raw)
    except (ValueError, TypeError):
        channels = 0
    layout = (props.get("Audio Track Type") or "").lower()
    return channels, layout

def parse_resolution(value):
    """'3840x2160' -> (3840, 2160); None when the clip has no picture (e.g. audio-only MXF)."""
    try:
        w, h = (int(part) for part in str(value).lower().split('x'))
        return (w, h) if w > 0 and h > 0 else None
    except ValueError:
        return None

def wait_for_render(project, job_id) -> bool:
    """
    Waits for the render, cancelling it if its progress stops moving for RENDER_STALL_MINUTES.
    Returns False when it had to cancel.
    """
    last_pct, last_change = None, time.monotonic()
    last_report = -10
    while project.IsRenderingInProgress():
        beat()
        status = project.GetRenderJobStatus(job_id) or {}
        pct = status.get('CompletionPercentage')
        now = time.monotonic()
        if pct != last_pct:
            last_pct, last_change = pct, now
            if isinstance(pct, (int, float)) and pct >= last_report + 10:
                print(f"   … {pct:.0f}%")
                last_report = pct
        elif now - last_change > RENDER_STALL_MINUTES * 60:
            print(f"⏰ Render stuck at {pct}% for {RENDER_STALL_MINUTES} minutes; cancelling it.")
            project.StopRendering()
            return False
        time.sleep(1)
    return True

def transcode_with_resolve(resolve, project, clip_path: Path, out_file: Path, copy_dest: Path,
                           preset_to_use: str = PRESET_NAME) -> str:
    """
    Analyzes and transcodes a clip.
    Returns 'rendered' on success, 'copied' when the clip has no picture and was copied
    as-is to copy_dest, or 'failed'.
    """
    mp = project.GetMediaPool()
    storage = resolve.GetMediaStorage()
    if not (mp and storage):
        raise AbortRun("Resolve stopped answering (no media pool).")

    project.DeleteAllRenderJobs()
    for i in range(project.GetTimelineCount(), 0, -1):
        if tl := project.GetTimelineByIndex(i): mp.DeleteTimelines([tl])
    if clips := mp.GetRootFolder().GetClipList(): mp.DeleteClips(clips)

    print(f"📥 Importing for analysis: {clip_path.name}")
    items = storage.AddItemListToMediaPool([str(clip_path)])
    beat()
    if not items:
        print(f"❌ Import failed: {clip_path}"); return 'failed'
    clip = items[0]

    # Wait for the picture properties; timecode is optional (many clips have none)
    print("⏳ Waiting for Resolve to analyze clip properties...")
    props = {}
    for i in range(60):
        beat()
        props = clip.GetClipProperty() or {}
        if props.get("Resolution") and props.get("FPS"):
            print(f"   (Properties found on attempt {i+1})")
            break
        time.sleep(0.5)
    for _ in range(4):
        if props.get("Start TC") or props.get("Start Timecode"):
            break
        time.sleep(0.5)
        props = clip.GetClipProperty() or props

    if not props:
        print("❌ Could not get clip properties after import. Aborting transcode.")
        mp.DeleteClips([clip])
        return 'failed'

    resolution = parse_resolution(props.get('Resolution'))
    if not resolution:
        # No picture to encode (audio-only MXF and similar): keep the original untouched
        mp.DeleteClips([clip])
        print(f"🔈 No video in {clip_path.name}; copying the original into the archive instead.")
        copy_dest.parent.mkdir(parents=True, exist_ok=True)
        if not (copy_dest.exists() and copy_dest.stat().st_size == clip_path.stat().st_size):
            copy_file(clip_path, copy_dest)
        return 'copied'
    w, h = resolution

    try:
        fps_val = float(props.get('FPS'))
    except (TypeError, ValueError):
        print(f"❌ Resolve reported no usable frame rate ({props.get('FPS')!r}) for {clip_path.name}.")
        mp.DeleteClips([clip])
        return 'failed'

    raw_source_tc = props.get("Start TC") or props.get("Start Timecode")
    is_df = raw_source_tc and ';' in raw_source_tc

    base = out_file.stem
    out_folder = out_file.parent
    out_folder.mkdir(parents=True, exist_ok=True)


    if out_file.exists():
        print(f"⚠️ Corrupt output detected, deleting old file: {out_file}")
        try: out_file.unlink()
        except OSError as e: print(f"❌ Could not delete old file: {e}"); return 'failed'

    # The output is normally far smaller than the source; a quarter is a safe upper guess
    ensure_free_space(out_folder, clip_path.stat().st_size // 4)

    if abs(fps_val - 23.976) < 0.01: fps_str = "23.976"
    elif abs(fps_val - 29.97) < 0.01: fps_str = "29.97"
    elif abs(fps_val - 59.94) < 0.01: fps_str = "59.94"
    else: fps_str = f"{fps_val:.3f}".rstrip('0').rstrip('.')

    if is_df:
        fps_str += " DF"

    print(f"Configuring project timeline for: {w}x{h} @ {fps_str}")
    project.SetSetting("timelineUseCustomSettings", "1")
    project.SetSetting("timelineResolutionWidth", str(w))
    project.SetSetting("timelineResolutionHeight", str(h))
    project.SetSetting("timelineFrameRate", fps_str)

    tl_name = f"TL_{base}"
    timeline = mp.CreateEmptyTimeline(tl_name)
    if not timeline: print("❌ Failed to create timeline."); return 'failed'

    if raw_source_tc:
        print(f"Setting start timecode to: {raw_source_tc}")
        timeline.SetStartTimecode(raw_source_tc)

    channels, layout = get_audio_info(clip)
    if channels > 0:
        is_stereo = "stereo" in layout or channels == 2
        if is_stereo:
            print("🎧 Adding 1 STEREO audio track.")
            timeline.AddTrack("audio", "stereo")
        else:
            print(f"🎧 Adding {channels} MONO audio track(s).")
            for _ in range(channels):
                timeline.AddTrack("audio", "mono")

        print("🧹 Deleting default audio track...")
        timeline.DeleteTrack("audio", 1)
        time.sleep(0.5)
    else:
        print("🔇 No audio channels detected.")

    project.SetCurrentTimeline(timeline)
    if not mp.AppendToTimeline([clip]):
        print("❌ 'AppendToTimeline' failed."); return 'failed'

    video_items = timeline.GetItemListInTrack('video', 1) or []
    if not video_items:
        print("❌ Clip did not land on the video track."); return 'failed'

    if os.path.exists(drx_file):
        resolve.OpenPage("color")
        time.sleep(1)
        timeline_clip = video_items[0]
        node_graph = timeline_clip.GetNodeGraph()
        apply_grade_func = getattr(node_graph, 'ApplyGradeFromDRX', None)
        if callable(apply_grade_func):
            if apply_grade_func(str(drx_file), 1):
                print(f"✅ Applied grade to {timeline_clip.GetName()}")
            else:
                print(f"⚠️ Failed to apply grade to {timeline_clip.GetName()} (API returned false).")
        else:
            print(f"⚠️ Cannot apply grade: method not found on NodeGraph for {timeline_clip.GetName()}.")

    if not project.LoadRenderPreset(preset_to_use):
        raise AbortRun(f"Render preset '{preset_to_use}' could not be loaded.")
    # Resolve rejects the whole dict if any key is refused, so set the essentials separately
    if not project.SetRenderSettings({'TargetDir': str(out_folder), 'CustomName': base}):
        raise AbortRun("Resolve rejected the output folder/name render settings.")
    if not project.SetRenderSettings({'EncodingProfile': ENCODING_PROFILE}):
        raise AbortRun(f"Resolve rejected encoding profile '{ENCODING_PROFILE}'.")
    # Render at the clip's own size (the preset carries the size it was saved with)
    if not project.SetRenderSettings({'FormatWidth': w, 'FormatHeight': h}):
        print(f"⚠️ Could not set render size to {w}x{h}; using the timeline/preset size.")
    if not project.SetRenderSettings({'ExportVideo': True, 'ExportAudio': channels > 0}):
        print("⚠️ Could not set audio/video export flags; using the preset's.")

    resolve.OpenPage("deliver")
    time.sleep(1)
    job_id = project.AddRenderJob()
    if not job_id: print(f"❌ Failed to queue render for {base}."); return 'failed'

    print(f"🚀 Rendering job {job_id}...")
    if not project.StartRendering([job_id]):
        print("❌ Resolve refused to start the render."); return 'failed'
    finished = wait_for_render(project, job_id)

    status = (project.GetRenderJobStatus(job_id) or {}).get('JobStatus')
    print(f"🏁 Render job finished with status: {status}")

    if not finished or status != 'Complete':
        out_file.unlink(missing_ok=True)
        return 'failed'

    if not is_readable(out_file):
        print(f"⚠️ Integrity check failed on output file: {out_file.name}"); return 'failed'

    # Wrong codec or bit depth would affect every clip: stop rather than archive them all wrong
    codec_fmt = get_video_format(out_file)
    if codec_fmt and codec_fmt != EXPECTED_OUTPUT:
        out_file.unlink(missing_ok=True)
        raise AbortRun(f"Output is {codec_fmt[0]} {codec_fmt[1]}, expected {EXPECTED_OUTPUT[0]} {EXPECTED_OUTPUT[1]}. "
                       f"Check the render preset and encoding profile.")

    # Audio must match the source track for track (proxies and edits rely on it)
    want_audio = expected_audio_layout(channels)
    got_audio = get_audio_layout(out_file)
    if got_audio is not None and got_audio != want_audio:
        out_file.unlink(missing_ok=True)
        raise AbortRun(f"Audio layout is {got_audio} (channels per track) but the source needs {want_audio}. "
                       f"Check the render preset's audio track settings.")

    # A render that stopped early can still be a readable file: compare lengths
    try:
        expected = int(props.get('Frames')) / fps_val
    except (TypeError, ValueError):
        expected = None
    actual = get_duration_seconds(out_file)
    if expected and actual is not None and abs(actual - expected) > DURATION_TOLERANCE_SEC:
        print(f"❌ Output is {actual:.1f}s but the source is {expected:.1f}s; deleting it so it's redone next run.")
        out_file.unlink(missing_ok=True)
        return 'failed'

    print(f"✅ Integrity OK: {out_file.name}")
    if raw_source_tc:
        mp4_tc = get_timecode_from_mp4(out_file)
        # ffprobe may or may not keep the drop-frame ';' separator, so compare digits only
        source_tc_norm = raw_source_tc.replace(';', ':')
        if mp4_tc and mp4_tc.replace(';', ':') == source_tc_norm:
            print(f"🎉 SUCCESS: Timecode '{mp4_tc}' matches source.")
        elif mp4_tc:
            print(f"❌ WARNING: Timecode mismatch! Source: '{raw_source_tc}', Output: '{mp4_tc}'.")
        else:
            print("⚠️ Could not verify output timecode.")
    if keep_original_if_little_saved(clip_path, out_file, copy_dest):
        return 'kept'
    return 'rendered'


# ---------- reporting ----------

def print_summary(run):
    results, src = run["results"], run["src"]
    rendered = [r for r in results if r[1] == 'rendered']
    copied   = [r for r in results if r[1] == 'copied']
    skipped  = [r for r in results if r[1] == 'skipped']
    kept     = [r for r in results if r[1] == 'kept']
    failed   = [r for r in results if r[1] == 'failed']
    not_reached = run["total"] - len(results)

    print("\n========== Summary ==========")
    if run["abort_reason"]:
        print(f"🛑 Run stopped early: {run['abort_reason']}")
    print(f"🎬 Rendered: {len(rendered)}   ⏭️ Already done: {len(skipped)}   "
          f"📦 Original kept: {len(kept)}   "
          f"🔈 Copied (no video): {len(copied)}   ❌ Failed: {len(failed)}"
          + (f"   ⏸️ Not reached: {not_reached}" if not_reached else ""))

    done = rendered + skipped + kept
    try:
        src_bytes = sum(clip.stat().st_size for clip, _, out in done if clip.exists())
        out_bytes = sum(out.stat().st_size for clip, _, out in done if out.exists())
        if src_bytes:
            print(f"💾 Video: {format_size(src_bytes)} -> {format_size(out_bytes)} "
                  f"(saved {format_size(src_bytes - out_bytes)}, {out_bytes / src_bytes:.0%} of original)")
    except OSError:
        pass

    if failed:
        print("\n❌ Failed clips (re-run to retry):")
        for clip, _, _ in failed:
            print(f"   {clip.relative_to(src)}")
    if run["copy_failed"]:
        print("\n❌ Assets that could not be copied (re-run to retry):")
        for rel, err in run["copy_failed"]:
            print(f"   {rel}: {err}")
    if run["unreadable_dirs"]:
        print("\n⚠️ Folders that could not be read (their contents are NOT in the archive):")
        for line in run["unreadable_dirs"]:
            print(f"   {line}")
    if run["alpha_clips"]:
        print("\n🫥 These clips have an alpha channel and were archived as ProRes 4444 (.mov) to keep it:")
        for clip in run["alpha_clips"]:
            print(f"   {clip.relative_to(src)}")
    raw_skipped = run["raw_skipped"]
    if raw_skipped:
        total = sum(p.stat().st_size for p in raw_skipped if p.exists())
        print(f"\n📷 {len(raw_skipped)} RAW file(s) ({format_size(total)}) were NOT copied to the archive "
              f"(see --raw-exts). Examples:")
        for p in raw_skipped[:10]:
            print(f"   {p.relative_to(src)}")
        if any(p.suffix.lower() == ".dng" for p in raw_skipped):
            print("   Note: .dng can be CinemaDNG video, not just stills.")
    if run["log_path"]:
        print(f"\n📝 Log: {run['log_path']}")
    sys.stdout.flush()


# ---------- main ----------

def main():
    parser = argparse.ArgumentParser(description="Archive & transcode via Resolve")
    parser.add_argument('-s', '--source', help="Project root folder")
    parser.add_argument('-d', '--dest', help="Destination root folder")
    parser.add_argument('-v', '--video-exts', nargs='*', default=['.mxf', '.mp4', '.mov', '.crm', '.avi'], help="Video extensions to transcode")
    parser.add_argument('-r', '--raw-exts', nargs='*', default=['.arw', '.cr2', '.cr3', '.nef', '.dng'], help="Raw file extensions to leave out of the archive")
    parser.add_argument('-c', '--copy-dirs', nargs='*', default=[], help="Folder names (e.g. Export) whose videos are copied as-is instead of transcoded")
    args = parser.parse_args()

    src = Path(args.source) if args.source else select_folder_dialog("Select project root")
    dst = Path(args.dest) if args.dest else select_folder_dialog("Select destination root")
    src, dst = src.resolve(), dst.resolve()
    if not src.is_dir():
        sys.exit(f"❌ Source folder not found: {src}")
    archive_root = dst / f"{src.name}-archive"
    legacy_root = dst / f"{src.name}-265"   # name used before the switch to AV1
    if legacy_root.is_dir() and not archive_root.exists():
        print(f"ℹ️ Resuming the existing archive folder {legacy_root.name}")
        archive_root = legacy_root
    if archive_root == src or src in archive_root.parents:
        sys.exit(f"❌ The archive folder {archive_root} would sit inside the source folder. Pick another destination.")
    archive_root.mkdir(parents=True, exist_ok=True)

    log_path = archive_root / f"_archive_log_{datetime.now():%Y%m%d-%H%M%S}.txt"
    log_file = open(log_path, "a", encoding="utf-8", buffering=1)  # line-buffered: progress visible during the run
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    sys.stdout = Tee(sys.stdout, log_file)
    sys.stderr = Tee(sys.stderr, log_file)
    print(f"📂 Source: {src}\n📂 Archive: {archive_root}")

    run = {"results": [], "src": src, "total": 0, "abort_reason": None, "copy_failed": [],
           "unreadable_dirs": [], "alpha_clips": [], "raw_skipped": [], "log_path": log_path}
    stop_watchdog = start_watchdog(lambda: print_summary(run))
    resolve = project = None

    try:
        non_media_all, media_all, raw_skipped, unreadable = gather_files(src, args.video_exts, args.raw_exts, args.copy_dirs)
        media_all.sort(key=lambda p: p.suffix.lower() in LATE_EXTS)   # stable: keeps folder order within each group
        run.update(total=len(media_all), raw_skipped=raw_skipped, unreadable_dirs=unreadable)
        media_stems_by_dir = {}
        for m in media_all:
            media_stems_by_dir.setdefault(m.parent, set()).add(m.stem.lower())
        outputs = plan_outputs(media_all, src, archive_root)

        print("\n--- Copying Non-Media Assets ---")
        for f in non_media_all:
            beat()
            rel = f.relative_to(src)
            if f.suffix.lower() in SIDECAR_EXTS and f.stem.lower() in media_stems_by_dir.get(f.parent, set()):
                print(f"🔕 Skipping side-car asset: {rel}"); continue
            outp = archive_root / rel
            try:
                outp.parent.mkdir(parents=True, exist_ok=True)
                if outp.exists() and outp.stat().st_size == f.stat().st_size:
                    print(f"⏭️ Skipping existing: {rel}"); continue
                copy_file(f, outp)
                print(f"📋 Copied asset: {rel}")
            except OSError as e:
                print(f"❌ Could not copy {rel}: {e}")
                run["copy_failed"].append((rel, e.strerror or str(e)))

        resolve, pm = connect_to_resolve()
        if not (resolve and pm):
            raise AbortRun("Could not connect to DaVinci Resolve. Is Resolve Studio running?")

        print("\n--- Transcoding Media ---")
        project = load_or_import_project(resolve, pm)
        if not project:
            raise AbortRun("Could not set up the Resolve project and render preset.")

        preset_log_path = archive_root / "_archive_presets.json"
        preset_log = load_preset_log(preset_log_path)
        consecutive_failures = 0
        for i, clip_path in enumerate(media_all):
            beat()
            print(f"\n--- Processing file {i + 1}/{len(media_all)}: {clip_path.name} ---")

            rel = clip_path.relative_to(src)
            out_file = outputs[clip_path]
            out_file.parent.mkdir(parents=True, exist_ok=True)

            copy_dest = archive_root / rel
            preset = preset_for(clip_path) if clip_path.exists() else PRESET_NAME
            mp4_out = out_file
            has_alpha = clip_path.exists() and source_has_alpha(clip_path)
            if has_alpha:
                preset, out_file = ALPHA_PRESET_NAME, out_file.with_suffix(".mov")
            log_key = rel.as_posix()
            # Redo clips made with a different preset: camera clips archived before the camera preset existed
            # (no log entry, so the main preset) and any clip the log says was made with another preset
            made_with = preset_log.get(log_key, PRESET_NAME)
            if made_with != preset:
                stale = [p for p in {copy_dest: 0, out_file: 0, mp4_out: 0}
                         if p.exists() and (p in (out_file, mp4_out) or is_copy_of(p, clip_path))]
                if stale:
                    print(f"🔁 Archived with preset '{made_with}', but this clip now gets '{preset}'; redoing it.")
                    for p in stale: p.unlink()
            if is_copy_of(copy_dest, clip_path):
                print(f"✅ Original already kept: {rel}")
                run["results"].append((clip_path, 'kept', copy_dest))
                continue
            if out_file.exists() and is_readable(out_file):
                # Renders from before this check existed may be bigger than the source
                if clip_path.exists() and keep_original_if_little_saved(clip_path, out_file, copy_dest):
                    run["results"].append((clip_path, 'kept', copy_dest))
                    continue
                print(f"✅ Skipping already processed file: {rel}")
                run["results"].append((clip_path, 'skipped', out_file))
                continue

            if not clip_path.exists():
                print(f"❌ Source clip has gone missing: {rel}")
                run["results"].append((clip_path, 'failed', out_file))
                continue

            # Resolve crashed or was closed: try once to reconnect before giving up
            if not resolve_alive(resolve):
                print("⚠️ Lost the connection to Resolve. Trying to reconnect (start Resolve if it closed)...")
                resolve, pm = connect_to_resolve()
                project = load_or_import_project(resolve, pm) if (resolve and pm) else None
                if not project:
                    raise AbortRun("Resolve is no longer running and reconnecting failed.")

            try:
                if has_alpha:
                    run["alpha_clips"].append(clip_path)
                    status = encode_prores_alpha(clip_path, out_file, copy_dest)
                else:
                    if preset != PRESET_NAME:
                        print(f"🎛️ Camera-compressed source: using preset '{preset}'")
                    status = transcode_with_resolve(resolve, project, clip_path, out_file, copy_dest, preset)
            except (AbortRun, KeyboardInterrupt):
                raise
            except Exception as e:
                # One bad clip must not stop the rest of the batch
                print(f"❌ Unexpected error on {rel}: {type(e).__name__}: {e}")
                status = 'failed'
                try:
                    project.DeleteAllRenderJobs()
                except Exception:
                    pass
            if status == 'failed':
                print(f"⚠️ Processing failed for: {rel}. Skipping to next file.")
            run["results"].append((clip_path, status, copy_dest if status == 'kept' else out_file))
            if status in ('rendered', 'kept'):
                preset_log[log_key] = preset
                try: save_preset_log(preset_log_path, preset_log)
                except OSError as e: print(f"⚠️ Could not update {preset_log_path.name}: {e}")

            consecutive_failures = consecutive_failures + 1 if status == 'failed' else 0
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                raise AbortRun(f"{consecutive_failures} clips failed in a row; Resolve, the GPU or the disk "
                               f"may be in a bad state. Check Resolve, then re-run to resume.")

        print("\n✅ Archive & transcode complete!")
    except AbortRun as e:
        run["abort_reason"] = str(e)
        print(f"\n🛑 {e}")
    except KeyboardInterrupt:
        run["abort_reason"] = "cancelled with Ctrl+C"
        print("\n🛑 Cancelled. Stopping any render in progress...")
        try:
            if project and project.IsRenderingInProgress():
                project.StopRendering()
        except Exception:
            pass
    finally:
        stop_watchdog.set()
        print_summary(run)

    if sys.stdin and sys.stdin.isatty():
        if IS_WIN:
            os.system("pause")
        else:
            input("Press Enter to exit…")
    log_file.close()
    sys.exit(1 if run["abort_reason"] or any(r[1] == 'failed' for r in run["results"]) else 0)


if __name__ == '__main__':
    main()
