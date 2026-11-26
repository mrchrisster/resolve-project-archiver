#!/usr/bin/env python3

"""
archive_and_transcode.py

Archives a video project by:
  1. Copying non-media assets (excluding video/raw files) into <Project>-archive (named <Project>-265).
  2. Transcoding each media file (video/raw) via DaVinci Resolve to H.265 NVIDIA NVENC
     in an MP4 container, placing the output alongside the assets in the same archive folder,
     preserving folder structure.

This version uses a robust, documentation-based method for handling drop-frame timecode by
setting the timeline frame rate correctly (e.g., "59.94 DF") during creation.

Supports resuming interrupted transfers (skips existing good files, re-renders corrupted ones),
and runs a post-render integrity check using PyAV (or FFmpeg CLI fallback).
"""

import os
import sys
import shutil
import argparse
import subprocess
import time
import platform
from pathlib import Path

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
    DRP_PATH_DF       = str(SCRIPT_DIR / "Batch_H265_DF.drp")
    PRESET_XML_PATH   = str(SCRIPT_DIR / "Archive_H265_10bit_mac.xml")
    PRESET_XML_PATH_ALPHA = str(SCRIPT_DIR / "QT_Alpha_RenderSettings.xml")
    drx_file          = str(SCRIPT_DIR / "rawfix.drx")
elif IS_WIN:
    RESOLVE_PY_MODULE = r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting\Modules"
    RESOLVE_DLL_PATH  = r"C:\Program Files\Blackmagic Design\DaVinci Resolve"
    DRP_PATH          = str(SCRIPT_DIR / "Project_Archiver.drp")
    DRP_PATH_DF       = str(SCRIPT_DIR / "Batch_H265_DF.drp")
    PRESET_XML_PATH   = str(SCRIPT_DIR / "Batch_H265_RenderSettings.xml")
    PRESET_XML_PATH_ALPHA = str(SCRIPT_DIR / "QT_Alpha_RenderSettings.xml")
    drx_file          = str(SCRIPT_DIR / "rawfix.drx")
else:
    sys.exit("❌ Unsupported OS")
# --- END USER CONFIGURATION ---


PROJECT_NAME = "Batch_H265"
PROJECT_NAME_DF = "Batch_H265_DF"
PRESET_NAME = Path(PRESET_XML_PATH).stem
PRESET_NAME_ALPHA = Path(PRESET_XML_PATH_ALPHA).stem if os.path.exists(PRESET_XML_PATH_ALPHA) else None

EXCLUDE_DIRS = ["Exports", "Proxies", "Proxy"]
EXCLUDE_FILE_PATTERNS = ["_proxy"]

def connect_to_resolve():
    """Attach to an already-running DaVinci Resolve."""
    sys.path.insert(0, RESOLVE_PY_MODULE)
    if IS_WIN:
        os.add_dll_directory(RESOLVE_DLL_PATH)
    try:
        import DaVinciResolveScript as dvr
    except Exception as e:
        print(f"❌ Could not import DaVinciResolveScript: {e}")
        return None, None
    print("⏳ Connecting to Resolve scripting API...", end="", flush=True)
    resolve = None
    for _ in range(30):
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

def load_project(resolve, pm, project_type: str):
    """Loads a project based on type ('NDF' or 'DF'), importing it if necessary."""
    proj_name = PROJECT_NAME_DF if project_type == 'DF' else PROJECT_NAME
    drp_path = DRP_PATH_DF if project_type == 'DF' else DRP_PATH

    current_proj = pm.GetCurrentProject()
    if current_proj and current_proj.GetName() == proj_name:
        print(f"✅ Project '{proj_name}' is already loaded.")
        return current_proj

    project_list = pm.GetProjectListInCurrentFolder() or []
    if proj_name not in project_list:
        print(f"📦 Importing project '{proj_name}' from: {drp_path}")
        if not os.path.isfile(drp_path) or not pm.ImportProject(drp_path, proj_name):
            print(f"❌ Failed to import .drp at {drp_path}")
            return None
    
    if not pm.LoadProject(proj_name):
        print(f"❌ Failed to load project '{proj_name}'")
        return None
    project = pm.GetCurrentProject()
    print(f"✅ Loaded project: {project.GetName()}")

    resolve.OpenPage("deliver")
    time.sleep(1)
    if PRESET_NAME not in (project.GetRenderPresetList() or []):
        if not resolve.ImportRenderPreset(PRESET_XML_PATH):
            print(f"⚠️ Warning: render preset '{PRESET_NAME}' import may have failed.")
        else:
            print(f"✅ Imported render preset '{PRESET_NAME}'")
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

def gather_files(src: Path, video_exts, raw_exts):
    vset = {e.lower() for e in video_exts}
    skipset = {e.lower() for e in raw_exts}
    non_media, media = [], []
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        for f in files:
            p = Path(root) / f
            if any(pat in p.stem.lower() for pat in EXCLUDE_FILE_PATTERNS):
                continue
            suffix = p.suffix.lower()
            if suffix in skipset: continue
            if suffix in vset: media.append(p)
            else: non_media.append(p)
    return non_media, media

def is_readable(path: Path) -> bool:
    if not path.exists() or path.stat().st_size == 0: return False
    if HAVE_PYAV:
        try:
            with av.open(str(path)) as container:
                for frame in container.decode(video=0): break
            return True
        except Exception: return False
    p = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-t', '1', '-f', 'null', '-'], stderr=subprocess.PIPE, stdout=subprocess.DEVNULL)
    return p.returncode == 0

def has_alpha_channel(file_path: Path) -> bool:
    cmd = ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=pix_fmt', '-of', 'default=noprint_wrappers=1:nokey=1', str(file_path)]
    try:
        pix_fmt = subprocess.check_output(cmd, text=True, stderr=subprocess.PIPE).strip()
        return 'a' in pix_fmt
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False

def get_timecode_from_mp4(mp4_path):
    cmd = ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream_tags=timecode', '-of', 'default=noprint_wrappers=1:nokey=1', str(mp4_path)]
    try:
        return subprocess.check_output(cmd, text=True).strip() or None
    except Exception:
        return None

def transcode_with_resolve(resolve, project, clip_path: Path, src_root: Path, archive_root: Path):
    """
    Analyzes and transcodes a clip.
    Returns:
        - True: on successful transcode.
        - False: on a fatal error.
        - 'DF' or 'NDF' (str): if a project switch is required.
    """
    mp = project.GetMediaPool()
    storage = resolve.GetMediaStorage()

    # Clean project before import to ensure a clean slate for analysis
    project.DeleteAllRenderJobs()
    for i in range(project.GetTimelineCount(), 0, -1):
        if tl := project.GetTimelineByIndex(i): mp.DeleteTimelines([tl])
    if clips := mp.GetRootFolder().GetClipList(): mp.DeleteClips(clips)
    
    # --- CORE LOGIC: Import ONCE, then analyze ---
    print(f"📥 Importing for analysis: {clip_path.name}")
    items = storage.AddItemListToMediaPool([str(clip_path)])
    if not items:
        print(f"❌ Import failed: {clip_path}"); return False
    clip = items[0]

    print("⏳ Waiting for Resolve to analyze clip properties...")
    props = None
    for i in range(60): # Poll for up to 30 seconds
        props = clip.GetClipProperty()
        if props and (props.get("Start TC") or props.get("Start Timecode")):
            print(f"   (Properties found on attempt {i+1})")
            break
        time.sleep(0.5)

    if not props:
        print("❌ Could not get clip properties after import. Aborting transcode.")
        mp.DeleteClips([clip])
        return False

    raw_source_tc = props.get("Start TC") or props.get("Start Timecode")
    is_df = raw_source_tc and ';' in raw_source_tc
    required_type = 'DF' if is_df else 'NDF'
    required_project_name = PROJECT_NAME_DF if required_type == 'DF' else PROJECT_NAME

    # If the current project is wrong, bail and signal a switch.
    if project.GetName() != required_project_name:
        print(f"🔬 Analysis: Mismatch! Clip requires '{required_type}' project, but '{project.GetName()}' is loaded.")
        mp.DeleteClips([clip]) # Clean up before bailing
        return required_type

    # --- If we reach here, the correct project is loaded. Proceed with transcode. ---
    print(f"✅ Correct project '{project.GetName()}' loaded. Proceeding with transcode.")
    base = clip_path.stem
    rel = clip_path.relative_to(src_root)
    out_folder = archive_root / rel.parent
    out_folder.mkdir(parents=True, exist_ok=True)

    use_alpha = has_alpha_channel(clip_path)
    out_file = out_folder / f"{base}.mov" if use_alpha else out_folder / f"{base}.mp4"
    preset_to_use = PRESET_NAME_ALPHA if use_alpha else PRESET_NAME

    if out_file.exists():
        print(f"⚠️ Corrupt output detected, deleting old file: {out_file}")
        try: out_file.unlink()
        except OSError as e: print(f"❌ Could not delete old file: {e}"); return False

    # --- CORRECT TIMELINE SETUP ---
    w, h = map(int, props['Resolution'].split('x'))
    fps_val = float(props.get('FPS') or 23.976)
    
    # Normalize FPS to strings Resolve expects
    if abs(fps_val - 23.976) < 0.01: fps_str = "23.976"
    elif abs(fps_val - 29.97) < 0.01: fps_str = "29.97"
    elif abs(fps_val - 59.94) < 0.01: fps_str = "59.94"
    else: fps_str = f"{fps_val:.3f}".rstrip('0').rstrip('.')

    # Append " DF" to the frame rate string if the clip is drop-frame
    if is_df:
        fps_str += " DF"
    
    print(f"Configuring project timeline for: {w}x{h} @ {fps_str}")
    project.SetSetting("timelineUseCustomSettings", "1")
    project.SetSetting("timelineResolutionWidth", str(w))
    project.SetSetting("timelineResolutionHeight", str(h))
    project.SetSetting("timelineFrameRate", fps_str) # Use the new combined string
    
    tl_name = f"TL_{base}"
    timeline = mp.CreateEmptyTimeline(tl_name)
    if not timeline: print("❌ Failed to create timeline."); return False
    
    # The timeline is now correctly created as DF or NDF.
    # We still set the start timecode for accuracy.
    if raw_source_tc:
        print(f"Setting start timecode to: {raw_source_tc}")
        timeline.SetStartTimecode(raw_source_tc)
    # --- END CORRECT TIMELINE SETUP ---

    project.SetCurrentTimeline(timeline)
    if not mp.AppendToTimeline([clip]):
        print("❌ 'AppendToTimeline' failed."); return False
    
    project.LoadRenderPreset(preset_to_use)
    project.SetRenderSettings({'TargetDir': str(out_folder), 'CustomName': base})

    resolve.OpenPage("deliver")
    time.sleep(1)
    job_id = project.AddRenderJob()
    if not job_id: print(f"❌ Failed to queue render for {base}."); return False
    
    print(f"🚀 Rendering job {job_id}...")
    project.StartRendering([job_id])
    while project.IsRenderingInProgress(): time.sleep(1)
    
    status = project.GetRenderJobStatus(job_id).get('JobStatus')
    print(f"🏁 Render job finished with status: {status}")
    
    if status != 'Complete': return False
    
    if not is_readable(out_file):
        print(f"⚠️ Integrity check failed on output file: {rel}"); return False
    
    print(f"✅ Integrity OK: {rel}")
    if raw_source_tc:
        mp4_tc = get_timecode_from_mp4(out_file)
        source_tc_norm = raw_source_tc.replace(';', ':')
        if mp4_tc and mp4_tc == source_tc_norm:
            print(f"🎉 SUCCESS: Timecode '{mp4_tc}' matches source.")
        elif mp4_tc:
            print(f"❌ WARNING: Timecode mismatch! Source: '{source_tc_norm}', Output: '{mp4_tc}'.")
        else:
            print("⚠️ Could not verify output timecode.")
    return True

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Archive & transcode via Resolve")
    parser.add_argument('-s', '--source', help="Project root folder")
    parser.add_argument('-d', '--dest', help="Destination root folder")
    parser.add_argument('-v', '--video-exts', nargs='*', default=['.mxf', '.mp4', '.mov', '.crm', '.avi'], help="Video extensions to transcode")
    parser.add_argument('-r', '--raw-exts', nargs='*', default=['.arw', '.cr2', '.cr3', '.nef', '.dng'], help="Raw file extensions to ignore")
    args = parser.parse_args()

    src = Path(args.source) if args.source else select_folder_dialog("Select project root")
    dst = Path(args.dest) if args.dest else select_folder_dialog("Select destination root")
    archive_root = dst / f"{src.name}-265"
    archive_root.mkdir(parents=True, exist_ok=True)

    non_media_all, media_all = gather_files(src, args.video_exts, args.raw_exts)
    media_stems_by_dir = {}
    for m in media_all:
        media_stems_by_dir.setdefault(m.parent, set()).add(m.stem.lower())

    print("\n--- Copying Non-Media Assets ---")
    for f in non_media_all:
        rel = f.relative_to(src)
        if f.stem.lower() in media_stems_by_dir.get(f.parent, set()):
            print(f"🔕 Skipping side-car asset: {rel}"); continue
        outp = archive_root / rel
        outp.parent.mkdir(parents=True, exist_ok=True)
        if outp.exists() and outp.stat().st_size == f.stat().st_size:
            print(f"⏭️ Skipping existing: {rel}"); continue
        shutil.copy2(f, outp)
        print(f"📋 Copied asset: {rel}")

    resolve, pm = connect_to_resolve()
    if not (resolve and pm):
        sys.exit(1)

    print("\n--- Transcoding Media ---")
    current_project = load_project(resolve, pm, 'NDF') # Start with NDF project
    if not current_project:
        print("❌ CRITICAL: Could not load initial project. Aborting.")
        sys.exit(1)

    # Use an index for retrying clips after a project switch
    clip_index = 0
    while clip_index < len(media_all):
        clip_path = media_all[clip_index]
        print(f"\n--- Processing file {clip_index + 1}/{len(media_all)}: {clip_path.name} ---")
        
        # Check for existing files BEFORE analysis
        rel = clip_path.relative_to(src)
        base = clip_path.stem
        out_folder = archive_root / rel.parent
        out_file_alpha = out_folder / f"{base}.mov"
        out_file_normal = out_folder / f"{base}.mp4"

        if (out_file_normal.exists() and is_readable(out_file_normal)) or \
           (out_file_alpha.exists() and is_readable(out_file_alpha)):
            print(f"✅ Skipping already processed file: {rel}")
            clip_index += 1
            continue

        result = transcode_with_resolve(resolve, current_project, clip_path, src, archive_root)
        
        if result is True:
            print(f"✅ Successfully processed: {rel}")
            clip_index += 1
        elif result is False:
            print(f"⚠️ Processing failed for: {rel}. Skipping to next file.")
            clip_index += 1
        else: # Result is 'DF' or 'NDF', indicating a required switch
            print(f"🔄 Switching Resolve project to '{result}' type...")
            current_project = load_project(resolve, pm, result)
            if not current_project:
                print(f"❌ CRITICAL: Failed to switch project. Aborting.")
                break
            # Do NOT increment clip_index, so we retry the same clip with the new project

    print("\n✅ Archive & transcode complete!")
    if IS_WIN:
        os.system("pause")
    else:
        input("Press Enter to exit…")
