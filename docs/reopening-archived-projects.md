# Reopening an archived project

An archive replaces the camera files with smaller MP4s. Each MP4 keeps the original's file name (only the extension changes), its timecode, frame rate and one mono track per audio channel. Everything else (project files, audio, graphics, stills) is copied as-is.

Edits made in Premiere Pro can be rebuilt from the archive in **DaVinci Resolve**. Premiere itself cannot use the Windows (AV1) archives yet; see [Premiere Pro and AV1](#premiere-pro-and-av1).

These steps were tested on the Barkerville project (Premiere Pro 2026 / 26.5.2, DaVinci Resolve Studio 21.1.1, November 2026). The test timeline had 12 video tracks, 18 audio tracks, nested sequences and 159 media files.

---

## In DaVinci Resolve (recommended)

### 1. Export the timeline from Premiere

1. Open the project in Premiere. Missing media is fine: leave the Link Media dialog with **Cancel**.
2. Open the sequence and click into its timeline.
3. **File > Export > Final Cut Pro XML…** and save the `.xml`.
4. Close the **Translation Report** box that appears. Premiere only finishes writing the XML after it is closed; an export left with the box open stays cut off and Resolve cannot read it.

The report (`FCP Translation Results … .txt`, saved next to the XML) lists what XML cannot carry, such as Canon RAW source settings and Premiere effects.

### 2. Set up a new Resolve project

1. Create a new, empty project.
2. **Project Settings > Image Scaling > Input Scaling: Center crop with no resizing.**
   Do this **before** importing. Premiere stores its own scaling in the XML (for example 50% for a 4K clip in an HD sequence). With Resolve's default "Scale entire image to fit" the clip is scaled twice and shows at a quarter of the frame. Changing the setting after the import did not fix the already-imported timeline.

### 3. Import the XML

1. **File > Import > Timeline…** (Ctrl+Shift+I) and pick the XML.
2. In the **Load XML** dialog:
   - ✅ Automatically import source clips into media pool
   - ✅ **Ignore file extensions when matching** (A001.MXF in the edit finds A001.mp4 in the archive)
   - ✅ Use sizing information
3. Click **OK** and choose the **archive folder** (e.g. `H:\2020-11 - Osisko Barkerville-archive`) when Resolve asks where the source clips are.
4. Resolve may report that a few clips were not found. Answer **No** and read the import log.

Items that are **expected** to be missing:
- **Black Video** and **Graphic** items. These are Premiere-only (black slugs and titles/MOGRTs) and never carry over in XML.

### 4. Fix leftovers with Reconform from Media Storage

For clips that came in offline:

1. On the timeline, select everything (click the timeline, **Ctrl+A**).
2. Right-click a clip and untick **Conform Lock Enabled** (applies to all selected clips).
3. In the media pool, right-click the timeline > **Timelines > Reconform From Media Storage…**
4. Set:
   - Attempt to reconform: **All Clips**
   - ✅ Set clips to Conform Lock Enabled after conform
   - Conform Options: only ✅ **File Name**, with **Loose file name match** (untick Timecode)
   - Conform folder: the archive folder
5. **OK**.

Matching by file name alone ignores timecode. This also helps with the clips described under [Slowed-down clips](#slowed-down-high-frame-rate-clips).

### 5. Check

- **Stills with the same name in several folders.** Matching by name (ignoring extensions) can pick the wrong copy. In the Barkerville test:
  - four historic photos linked to the TIF versions in another folder instead of the JPGs the edit used,
  - a numbered texture (`film texture1.jpg`) was read as an image sequence,
  - a same-named logo `.psd` from another folder was pulled in.
  Look these over and relink by hand where needed (right-click > **Replace Selected Clip…**).
- **Nested sequences** come in as compound clips. Open them to check their contents.
- **Effects and grades** from Premiere (Lumetri, Canon RAW source settings, most effects) do not transfer. LUTs can be brought back; see the next step.

### 6. Bring back the LUTs

The archive keeps the camera's log image: nothing from the Premiere grade is baked in. Lumetri LUTs are lost in the XML, but the `.cube` files are in the archive (usually a `LUTS` folder) and can be reapplied.

1. **Find which clips had a LUT.** The XML still lists each clip's Lumetri effect with its **Input LUT** and **Look** settings, but only as a menu index, not the file name:
   - `<name>Input LUT</name>` … `<value>…,1,…</value>`: a LUT is set (0 = none).
   - The LUT file paths are stored, encoded, in the `.prproj` itself.
   In Barkerville, every Canon RAW clip and most CamB/CamC clips had the same Input LUT (`c200_to_Alexa_v2.cube`). No clip had a Look set.
2. **Check against the finished export.** Take a frame from the export in `06_EXPORTS` and compare it with the archive frame with and without each LUT (ffmpeg's `lut3d` filter is quick for this). In Barkerville the Input LUT alone matched the export. Adding the second LUT in the folder (a Tetrachrome film look) did not, so it wasn't used in that edit.
3. **Apply in Resolve.**
   - Copy the `.cube` into Resolve's LUT folder: `C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\LUT\` (for example into a subfolder `Archive`). Resolve does not accept a LUT from an arbitrary path.
   - Click **Update Lists** on the LUT browser (or restart Resolve).
   - Select the clips on the Color page, right-click a clip > **LUT** > the LUT. Or script it:
     ```python
     project.RefreshLUTList()
     item.GetNodeGraph().SetLUT(1, r"Archive\c200_to_Alexa_v2.cube")
     ```
   In the Barkerville test this put the LUT on 52 timeline items (41 clips), and the result matched the Premiere export.

---

## Known issues

### Slowed-down high-frame-rate clips

Footage shot at 60/120 fps and set to play at 23.976 in Premiere (**Interpret Footage**) is timecoded by Premiere at the slowed-down rate: a clip whose camera timecode is 00:40:58 appears in the XML as 03:24:50 (five times later). The archive file keeps the camera timecode. Resolve then reports a timecode mismatch and may leave the clip offline.

Fix: use the File Name-only reconform above, then check the clip's speed and in/out points against the Premiere edit.

### Clips with transparency

Clips with an alpha channel (animated logos, graphics) are archived as **ProRes 4444** `.mov` files rather than MP4, so the transparency is kept. They relink like any other clip; with *Ignore file extensions when matching* the extension doesn't matter.

### Damaged source files

Clips that could not be decoded when the archive was made are missing from the archive and are listed as failed in its log (`_archive_log_*.txt`). They appear offline.

---

## Premiere Pro and AV1

Premiere Pro 2026 (26.5.2) **cannot decode AV1** on Windows, even with Microsoft's AV1 Video Extension installed. Tested:

| File                                   | Result                                           |
|----------------------------------------|--------------------------------------------------|
| AV1 10-bit (as rendered by Resolve)    | ❌ "The file has an unsupported compression type" |
| AV1 10-bit, video only                 | ❌ same                                           |
| AV1 8-bit                              | ❌ same                                           |
| AV1 with audio                         | ⚠️ imports as audio only                         |
| H.265 10-bit                           | ✅ imports                                        |

Premiere's **Link Media** dialog does find the archive files. Untick **File Extension**, keep **File Name**, then **Locate** and **Search** in the archive folder. But linking then fails with "The importer reported a generic error", because Premiere cannot open AV1.

Until Premiere supports AV1, open archived Premiere edits in Resolve as described above. Archives made on macOS are H.265, which Premiere imports, so they should relink directly in Premiere with the Link Media steps above (not yet tested end to end).
