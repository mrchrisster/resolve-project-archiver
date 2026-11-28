# Resolve Project Archiver

> Archive whole video projects into a small, high-quality copy using DaVinci Resolve. A 2.7 TB project became 176 GB (about 15× smaller) with the folder structure intact.

![Python](https://img.shields.io/badge/python-3.9%2B-blue)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS-lightgrey)
![License](https://img.shields.io/badge/license-MIT-green)

---

## 🎯 Overview

**Resolve Project Archiver** walks through a project folder and builds a matching archive folder next to your chosen destination:

- Every video clip is transcoded through **DaVinci Resolve Studio**:
  - On Windows: 10-bit **AV1** using NVIDIA NVENC.
  - On macOS: 10-bit **H.265**.
- Everything else (project files, audio, graphics, documents) is copied as-is.

It is meant for production companies archiving old projects that are unlikely to be opened again, or for sharing a project with remote editors.

---

## 🧩 What it does

- 🎬 **Encoding by source type** (Windows)
  - Camera RAW (e.g. Canon CRM), MXF, ProRes and other high-bitrate sources: AV1 constant QP 60 (`Archive_AV1_QP60.xml`). This stays visually lossless.
  - Long-GOP H.264/H.265 camera files (drones, mirrorless and phone footage, long-GOP MXF such as Canon C200): AV1 constant QP 80 (`Archive_AV1_QP80.xml`). At QP 60, AV1 reproduces these almost exactly and barely saves space. QP 80 is 1.6–5× smaller and held up under a strong grade in tests.
  - Clips with an **alpha channel** (animated logos, graphics) are encoded by ffmpeg to ProRes 4444 at a lighter setting (`.mov`, about a third smaller than QuickTime Animation). MP4 cannot hold alpha.
  - If a render is not at least **25% smaller** than the source, the original is copied instead.
  - RAW and MXF are processed first; camera MP4/MOV files come last.
- 🔊 **Audio**: every source channel is kept as its own mono track.
- ⏱️ **Timecode, resolution and frame rate** follow each source clip, including drop-frame.
- 🔁 **Resumable**:
  - Re-running skips clips that are already done and pass an integrity check (PyAV or FFmpeg).
  - `_archive_presets.json` records which preset made each clip, so changing a preset redoes only the affected clips.
- 🛡️ **Built to run unattended**:
  - Stalled renders are cancelled.
  - If Resolve crashes, the script reconnects once.
  - A full disk, or several failures in a row, stops the run cleanly.
  - Each run writes a log into the archive folder.
- 🧹 **Left out of the archive**:
  - `_proxy` files and `Proxy`/`Proxies`/`_Proxies`/`ProxyMedia`/`Exports`/`RenderCache` folders.
  - Camera metadata sidecars (e.g. `A001.XML` next to `A001.MXF`).
  - Premiere waveform caches (`.pkf`) and macOS metadata (`.AppleDouble`, `._*`, `.DS_Store`).
- 📷 RAW stills (`.arw`, `.cr2`, `.cr3`, `.nef`, `.dng`, …) are not copied; the summary lists them.

---

## ✅ Requirements

| Component       | Requirement                                                           |
|-----------------|-----------------------------------------------------------------------|
| OS              | Windows 10/11 or macOS                                                |
| Python          | 3.9+                                                                  |
| Python packages | `av` (PyAV, optional, faster integrity checks)                        |
| Tools           | `ffmpeg` / `ffprobe` on PATH                                          |
| Video editor    | DaVinci Resolve **Studio** (the free version has no scripting API)    |
| GPU (Windows)   | NVIDIA RTX 40-series or newer (AV1 NVENC)                             |

#### macOS
```
brew install python@3.9 python-tk@3.9 ffmpeg
pip3.9 install av
```

---

## ⚙️ Usage

1. Start DaVinci Resolve Studio.
2. Run:

```bash
python archive_and_transcode.py -s "D:\Projects\MyVideoProject" -d "E:\Archive"
```

To copy a folder's videos as-is instead of transcoding them (for example finished exports), add `--copy-dirs Export`; it matches folders with that name at any depth.

On Windows you can also run `__Start Davinci Encoder.ps1` with the same arguments. Leave out `-s`/`-d` to pick the folders in a dialog.

The script imports `Project_Archiver.drp` and the render presets into Resolve by itself. Paths are set at the top of `archive_and_transcode.py`.

---

## 📁 Input / output example

```
MyVideoProject/                      MyVideoProject-archive/
├── A001_C001.mov                    ├── A001_C001.mp4          ← AV1
├── A001_C001_proxy.mov  ← skipped   ├── DJI_0001.mp4           ← AV1 QP 80
├── DJI_0001.MP4                     ├── Graphics/
├── Graphics/                        │   └── logo.png           ← copied
│   └── logo.png                     ├── _archive_presets.json
                                     └── _archive_log_<date>.txt
```

Archive folders made by older versions (`<Project>-265`) are found and resumed automatically.

---

## 📦 Supported video formats

`.mxf`, `.mp4`, `.mov`, `.crm`, `.avi` (change with `--video-exts`)

## 🔁 Reopening an archived project

Archived MP4s keep the original file names (only the extension changes), timecode and audio channels, so edits can be relinked to them.

- **DaVinci Resolve**: export the edit from Premiere as Final Cut Pro XML, then import it in Resolve with *Ignore file extensions when matching* and point it at the archive folder. Hardware AV1 decoding (NVIDIA RTX 30-series and newer) keeps playback smooth. Lumetri grades don't transfer, but the project's LUTs can be reapplied.
- **Premiere Pro**: cannot open the Windows (AV1) archives yet. Premiere 2026 does not decode AV1.

Step-by-step guide, settings and known issues: [docs/reopening-archived-projects.md](docs/reopening-archived-projects.md)

## ⚠️ Known limits

- Premiere Pro cannot decode AV1 (tested with 26.5.2), so Windows archives open in Resolve, not Premiere. See the guide above.
- Clips that Resolve cannot decode (damaged source files) are reported as failed and left out.
