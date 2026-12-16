# Video Face & Frame Restoration — Master Implementation Plan

**Target Repository:** `/Users/ofir/git/video_processing` (`video-audio-cleaner` / Video Master GUI)  
**Target Hardware:** Apple Silicon Mac (M5 Pro, 48 GB Unified Memory, macOS, VideoToolbox + MPS + CoreML + MLX)  
**Reference Inputs:**
- Architecture & ML pipeline specification: `/Users/ofir/git/video_processing_face_restore/carbon_implementation_plan_for_neon.md` (incorporating all `carbon_review.md` mathematical & bug fixes)
- Still-photo remake & face-redraw patterns: `/Users/ofir/git/colorize_pictures_v2` (`remake.py`, `faceblend.py`, `superres.py`, `faceref.py`, `faceref/runner.py`, `face_detail.py`, `faces.py`)
- Primary test benchmark: Project **`Parents wedding`** (`/Users/ofir/Documents/converted video tapes/parents_wedding_2nd_copy.mp4`, `1280×720`, `30 fps`, `SAR 1.066667`, `~2 Mbps H.264`), section **`9:55–10:55`** (`595s–655s`, 60 s), with high-res reference stills in **`/Users/ofir/Documents/Wedding Yossi and Rachel`**.

---

## 1. Product Goal & User Experience

Add **section-based Video Face & Frame Restoration** directly into the existing **Edit** workspace of Video Master (`clean-audio-gui`, Svelte 5 + FastAPI + CLI), mirroring the mental model and ergonomics of **Clean audio**:

1. **Trigger from Edit (Stretch or Clip):**
   - In the **Source viewer**, mark an `In`–`Out` range (e.g., `9:55–10:55`) and click **"Clean faces in this stretch…"** (next to *"Clean this stretch…"*).
   - Or select a clip on the **Timeline** and click **"Clean faces in this clip…"** in the clip inspector (next to *"Clean this clip…"*).
2. **Choose Reference Photos Folder (Remembered per Project):**
   - Pick a local folder of high-resolution still photos from the event (e.g., `/Users/ofir/Documents/Wedding Yossi and Rachel`) via the existing native folder dialog (`/api/fs/pick?kind=dir`) or in-app `FolderBrowser.svelte` (extended to display photo counts).
   - The folder path and its analyzed people gallery are saved on the project (`project.face_gallery`) so subsequent sections in *"Parents wedding"* reuse the indexed & verified people automatically.
3. **Two-Phase Human-in-the-Loop Flow with Explicit Photo Attribution:**
   - **Phase 1 — Analyze & Match (fast, ~1–2 min for 60 s):** Clusters faces in the stills folder (cached per folder), cleans/normalizes the selected video section, detects & tracks faces bidirectionally, and matches video tracks to people in the stills.
   - **Phase 2 — Verify Attribution & Plan (mandatory review gate before rendering):**
     - Before touching a single output pixel, the UI clearly tells the user who is being restored and from which exact photos:
       > **Taking faces of `Yossi` (3 tracks, 14.2 s) from 5 photos:** `IMG_0012.jpg`, `IMG_0019.jpg`, `IMG_0034.jpg`, `IMG_0041.jpg`, `IMG_0058.jpg`
     - Each person row displays:
       - Inline editable name (`Person 1` → `Yossi`, `Rachel`, …)
       - Video track keyframes alongside the **exact source photo crops** (with filename, yaw angle, sharpness score, and checkbox to **exclude** any photo)
       - Alerts for `maybe_same` photo clusters (1-click **Merge** / **Keep Separate**) and intra-cluster outlier photos
       - Per-person policy (`Restore faces` / `Label only` / `Skip`) and per-track overrides (`Reassign person`, `Skip track`, `Hero PuLID Keyframe`)
       - Non-face frame reconstruction mode selector (`Video Super-Res (SeedVR2)` / `Keyframe Remake (FLUX.3/FLUX.2)` / `Off — Photochemical Only`) + optional scene description prompt (e.g., *"white lace wedding dress, dark suit, floral bouquet"*)
   - **Phase 3 — Reconstruct & Render:**
     - Runs Non-Face Frame Reconstruction (clothes, hands, hair, backgrounds) + Face Restoration + Likeness Safety Gate + Photochemical Paste-Back + Encode.
     - Automatically attaches the restored video stretch (`clip.video`) to the timeline clip (keeping `clip.audio` completely independent!) and marks the restored range on the Source strip.
     - Provides a **Review & Likeness Loupe** (Before/After wipe player, Tri-Crop Loupe showing `Original frame | Restored frame | Closest-Yaw Still with filename`, Likeness Sparkline, and Borderline/Rejected triage).

---

## 2. Core Principles ("First, Do No Harm")

Inherited from `carbon_implementation_plan_for_neon.md` and `colorize_pictures_v2`:

1. **Track-Level Identity Decisions:** Identity is earned per track across multiple frames, never guessed per frame. Unknown guests pass through untouched (`unknown_mode: passthrough`).
2. **Quantitative Grayscale-Normalized Likeness Guard (0–100%):** Every restored face crop is verified post-enhancement against both the still photos (`likeness_ref`) and the original video frame (`likeness_scan`) using grayscale-normalized embeddings (immune to VHS/Super-8 color casts). Frames `< 50%` (or violating impostor margin against relatives) fall back automatically to the cleaned original frame; tracks with `> 30%` failing frames revert cleanly.
3. **100% Cosine Similarity Everywhere:** All thresholds in Python, YAML, JSON, and UI use cosine similarity $\in [-1, 1]$ (higher = more similar; `reid_min_sim: 0.40`, never `reid_distance`).
4. **Source-Type Awareness (`tape` vs `super8`) & SAR Normalization:**
   - `parents_wedding_2nd_copy.mp4` is a **converted video tape** (`1280×720`, `30 fps`, `SAR 1.066667`, `~2 Mbps`), *not* raw Super-8 film.
   - Normalize non-square pixels to square pixels (`SAR 1:1`, e.g., `1366×720` or exact `display_width × height`) before detection/tracking so faces are never distorted by 6.7%.
   - Provide explicit `tape` (default for VHS/Hi8/digital transfers) and `super8` (film transfer) clean presets so converted tapes are not forced through Super-8 film curves, heavy film grain, or aggressive cadence decimation.
5. **Strict Process & Memory Isolation:**
   - Keep `./venv` (Python 3.11, `numpy < 2.0` for `DeepFilterNet 0.5.6`) untouched.
   - Run heavy ML stages in isolated worker virtualenvs (PyTorch/ONNX worker vs MLX/mflux worker vs PuLID-FLUX worker) — **never co-resident in RAM/Metal** — so process exit returns Metal heaps cleanly to macOS.
   - Wrap every heavy worker in both `video_processing`'s `memory.py` budget watchdog and `colorize_pictures_v2`'s `sysctl -n vm.swapusage` swap guard (`swap_limit_gb: 10.0`).
6. **CLI-First Reproducibility:** Following `commands.py`, every GUI job is an exact `clean-audio-faces ...` CLI invocation emitting `--progress json` events through `JobQueue`'s `"ml"` lane.

---

## 3. System Architecture & Integration into `video_processing`

### 3.1 High-Level Data Flow

```mermaid
flowchart TB
    subgraph UI["Existing Video Master GUI (Svelte 5 + TS, 127.0.0.1:8787)"]
        EDIT["Edit Workspace (Editor.svelte)<br/>Source Stretch / Clip Inspector -> Clean Faces"]
        ATTR["Verify & Attribution Modal<br/>'Taking faces of X from photos A, B, C...'<br/>Merge/Split, Photo Checkboxes, Remake Mode"]
        LOUPE["Likeness & Review Loupe Modal<br/>Before/After Wipe, Tri-Crop + Still Filename,<br/>Likeness Sparkline, Triage Filter"]
    end

    subgraph Server["Existing FastAPI Server (video_audio_cleaner/gui/)"]
        API["Face Restore Routes (/api/faces/*)<br/>Gallery, Analyze, Verify, Render, Crops, Media"]
        JOBQ["Existing JobQueue ('ml' lane + SSE)<br/>Memory Watchdog + Swap Guard"]
        PROJ["projects.py + export.py<br/>Clip.video alongside Clip.audio"]
    end

    subgraph Engine["New Package: video_audio_cleaner/faces/ + clean-audio-faces CLI"]
        CACHE["Content-Addressed Cache<br/>OUTPUT_DIR/_faces/galleries/ & runs/"]
        STAGES["Stages 0..6 + Non-Face Reconstruction"]
        W_TORCH["Isolated Worker: .venvs/faces<br/>SCRFD, YOLOv8-face, glintr100, w600k_r50,<br/>HyperSwap/InSwapper, CodeFormer/GFPGAN,<br/>ParseNet/xseg, SAM 2.1, RAFT, LivePortrait"]
        W_MLX["Isolated Worker: .venvs/mlx<br/>SeedVR2-3B (Multi-Frame Video) +<br/>FLUX.3 Image Klein / FLUX.2 klein 9B (Remake)"]
        W_PULID["Isolated Worker: PuLID-FLUX<br/>2-process embed -> generate (Hero Keyframes)"]
    end

    EDIT --> ATTR --> API
    LOUPE <--> API
    API --> JOBQ --> STAGES
    STAGES --> CACHE
    STAGES --> W_TORCH
    STAGES -.->|"Never co-resident"| W_MLX
    STAGES -.->|"Opt-in Hero Tracks"| W_PULID
    CACHE --> PROJ
```

### 3.2 Package & File Layout (Inside `/Users/ofir/git/video_processing`)

```text
video_audio_cleaner/
├── faces/                              # New subpackage (all face & frame restoration logic)
│   ├── __init__.py
│   ├── cli.py                          # `clean-audio-faces` CLI (doctor, setup, gallery, analyze, render, spike)
│   ├── config.py                       # Pydantic v2 schemas: config.yaml, people.yaml, overrides.yaml, backends.yaml
│   ├── cache.py                        # Content-addressed hashing (<stage>/<hash8>/), .done markers, run.lock, SIGINT resume
│   ├── timeline.py                     # Rational FPS, SAR normalization, timeline.json, exact window/context_pad math
│   ├── color.py                        # Explicit BT.601/BT.709, float32 LAB match, low-freq L* lock, faceblend relight
│   ├── likeness.py                     # Grayscale-normalized dual likeness (ref + scan), 0-100% calibration, impostor margin
│   ├── attribution.py                  # Builds human-readable + structured "Taking faces of X from photos A, B, C..." manifest
│   ├── workers/
│   │   ├── guard.py                    # sysctl vm.swapusage swap guard + subprocess lifecycle
│   │   ├── env.py                      # Worker venv discovery/bootstrap (.venvs/faces, .venvs/mlx, pulid)
│   │   ├── pytorch_worker.py           # Subprocess worker for detection, tracking, embeddings, swap, enhance, masks, LivePortrait
│   │   ├── mlx_worker.py               # Subprocess worker for SeedVR2 multi-frame & FLUX.3/FLUX.2 keyframe remake
│   │   └── pulid_worker.py             # 2-process embed->generate 8-bit PuLID-FLUX + jasperai ControlNet (color-adapted)
│   ├── adapters/
│   │   ├── crop_align.py               # 5-pt & 1k3d68 templates, pixel-exact forward/inverse warp round-trips
│   │   ├── detectors.py                # SCRFD-10G + YOLOv8m-face + 1k3d68 3D pose & EAR
│   │   ├── embedders.py                # glintr100 (grayscale-normalized match), AdaFace (bench), w600k_r50 (swap)
│   │   ├── swappers.py                 # hyperswap_1b_256 / inswapper_128
│   │   ├── enhancers.py                # CodeFormer + GFPGAN v1.4 + clean_lines/clean_lower_face/mouth_evidence
│   │   └── masks.py                    # ParseNet/BiSeNet AND NOT xseg_occluder, eye_g glasses protection, SAM 2.1 head outline
│   ├── stages/
│   │   ├── s0_gallery.py               # Stills clustering (transitive cannot-link, EXIF/rotation, clothing 3-GMM LAB)
│   │   ├── s1_clean.py                 # Probe, SAR->1:1, tape/super8 clean, optional decimate/vidstab, exact 1x/2x lock
│   │   ├── s2_detect.py                # Low-thresh dual detection + grain-stripped canonical sharpness
│   │   ├── s3_track.py                 # Pan-comp bidirectional ByteTrack + IoU>=0.60 union, 1k3d68, RAFT/DIS gaps, M_smooth
│   │   ├── s4_identify.py              # Quality-weighted top-K ID, agreement check, re-ID, overrides, attribution.json
│   │   ├── s4b_nonface.py              # Non-face reconstruction: SeedVR2 multi-frame OR Keyframe FLUX Remake + Flow propagation
│   │   ├── s5_restore.py               # Scene-bounded face restore, Hero PuLID->LivePortrait, Likeness Gate, relight + MTF/motion PSF
│   │   └── s6_encode.py                # Final grade/grain (preset-aware), ProRes master + H.264 preview proxy + provenance.json
│   └── spike.py                        # M0 comparison grid generator (face engines x non-face engines on 5-10s slice)
├── gui/
│   ├── app.py                          # Add /api/faces/* routes & /media/faces/* crop/preview streaming
│   ├── commands.py                     # Add faces_analyze_argv(), faces_render_argv(), faces_setup_argv()
│   ├── jobs.py                         # Add "faces_analyze", "faces_render", "faces_setup" to ML_TYPES
│   ├── library.py                      # Index OUTPUT_DIR/_faces/runs/ alongside audio outputs
│   └── storage.py                      # Account for & allow pruning _faces caches
└── export.py                           # Support Clip.video (read picture from restored file while keeping Clip.audio independent)

gui/src/                                # Existing Svelte 5 Frontend
├── lib/
│   ├── edit.ts                         # Add ClipVideo interface on Clip + coveringVideoOutputs() helpers
│   ├── program.ts                      # Play Clip.video preview proxy when present on a clip
│   └── api.ts                          # Typed client functions for /api/faces/*
├── routes/
│   └── Editor.svelte                   # "Clean faces in this stretch/clip…" buttons, picture version selector, strip bars
└── faces/                              # New Svelte 5 components for face/frame restoration
    ├── CleanFacesModal.svelte          # Step 1: Select stills folder, preset (tape/super8), non-face mode, launch Analyze
    ├── AttributionReviewModal.svelte   # Step 2: "Taking faces of X from photos A, B, C…" verification, merge/split, track overrides, Render
    ├── FaceLoupeModal.svelte           # Step 3: Before/After wipe player, Tri-Crop Loupe, Likeness Sparkline, Triage queue
    ├── FaceSetupModal.svelte           # Model/venv readiness doctor (mirrors SubtitlesSetup.svelte)
    └── faces.svelte.ts                 # Reactive store for active face runs & awaiting clips
```

---

## 4. Detailed Technical Specification

### 4.1 Non-Face Frame Reconstruction ("Remake" for Video, Inspired by `colorize_pictures_v2`)

In `/Users/ofir/git/colorize_pictures_v2`, restoring clothes, hands, walls, and fabrics relies on two complementary tools:
- **`superres.py` (`SeedVR2-3B` 8-bit MLX)** with `keep_texture()` (recovers lost micro-texture without over-smoothing).
- **`remake.py` (`FLUX.3 Image Klein` / `FLUX.2 klein 9B` 8-bit MLX)** with `REMAKE_PROMPT` (re-renders fabric weave, lace, seams, buttons, hands, and backgrounds cleanly, preserving every person/object in place, while keeping heads outlined by SAM 2.1), followed by **`faceblend.py`** (`touch_up` grain/sharpness match + `relight` broad lighting transfer blurred to `0.16 * face_w` + local clarity).

**Key Video Challenge (Temporal Stability vs. Detail):**  
Running a single-frame image editor (`FLUX.3` / `FLUX.2`) independently on all 1,800 frames of a 60-second video causes severe **temporal flicker ("boil")** on fabric patterns, lace, and backgrounds, and would take hours.

Therefore, **Stage 4b (`s4b_nonface.py`)** implements **three selectable reconstruction modes** (and benchmarks them on `Parents wedding` `9:55–10:55` during Milestone 0):

| Mode | Engine | Best For | Temporal Consistency & Guardrails | Est. Speed (M5 Pro 48 GB) |
| :--- | :--- | :--- | :--- | :--- |
| **`seedvr2_video`** *(Default Recommended)* | **SeedVR2-3B Multi-Frame** (`T=9` or `T=17` causal chunks, 3-frame overlap) at 1x (`clean_1x.mov`) | Full 30–120 s stretches; sharpens clothes, flowers, hands, walls cleanly with minimal flicker | Native multi-frame temporal attention + **L* low-freq lock** (`sigma=8 px`) + **DIS optical-flow geometry check** (`anchor_max_px: 1.5`) + **Stage 0 clothing GMM chroma anchoring** + `keep_texture` blend (`blend_alpha: 0.65`) | ~2–6 s/frame (depends on resolution/chunk; benchmarked in M0) |
| **`keyframe_remake`** *(High-Detail Remake, inspired by `remake.py`)* | **FLUX.3 Image Klein** (8-bit MLX, or `FLUX.2 klein 9B`) on adaptive scene keyframes + **Bidirectional Optical-Flow Propagation** (`RAFT`/`DIS`) | Soft/heavily compressed shots where clothes (lace dress, suit weave) look mushy even after SeedVR2 | 1) Pick adaptive keyframes per scene (every ~15–25 frames or when flow disocclusion > 15%); 2) Run `FLUX.3` with `REMAKE_PROMPT` + optional user prompt (e.g., *"white lace wedding dress, dark suit"*); 3) Verify geometry alignment (`damage_repair` flow check); 4) Warp forward from $K_i$ and backward from $K_{i+1}$ using `RAFT`/`DIS` flow weighted by forward-backward consistency & time distance; 5) Optional lightweight temporal denoise/SeedVR2 stabilization pass; 6) Save blurred lighting field for **`faceblend.relight()`**! | ~15–25 s per keyframe (e.g. 60–90 keyframes for 60 s ≈ 15–30 min total; propagation ~0.1 s/frame) |
| **`off`** *(Photochemical Only)* | Classical tape/film clean + 2x Lanczos + `cas=0.4` | Fast turnaround or already-sharp footage where only faces need help | Zero generative non-face artifacts; 100% original garments & background | ~0.1 s/frame |

**Critical Integration Step (`faceblend.py` adapted to video):**  
Whenever `seedvr2_video` or `keyframe_remake` is active, restored faces pasted back in Stage 5 must match the newly crispened clothes/neck/hair around them so they don't look "pasted on":
- **Broad Lighting Transfer (`relight`):** Compute the broad luminance ratio between the remade frame and cleaned source frame inside the SAM/ParseNet head region, heavily blurred at `sigma = 0.16 * face_w` (so none of the editor's invented facial features bleed through, only scene light/shadow), **temporally smoothed over 5 frames**, and applied to the restored face!
- **Hair Strand Transfer (`_hair_texture` from `damage_repair.py`):** Allow the remade frame's high-frequency hair strands outside the inner face mask to blend into the hair zone.
- **Texture/Grain Match (`touch_up`):** Match the restored face's fine sharpness/grain floor to the surrounding remade collar/shoulders ring (replacing the Super-8 film blur target when the surrounding scene is sharp!).

---

### 4.2 Face Restoration & Redrawing (Incorporating Carbon Fixes + `colorize_pictures_v2`)

#### Stage 0: Stills Gallery & Clustering (`s0_gallery.py`)
- Recursively scans the chosen stills folder (`.jpg`, `.jpeg`, `.png`, `.heic`, `.tif`, `.tiff`, `.webp`; ignores hidden files).
- Handles EXIF orientation first; if 0 faces detected on a scan, automatically retries at `90°, 180°, 270°` and stores rotation in `gallery.json`.
- Detects with `SCRFD-10G` (`score >= 0.50`, `min_still_face_px: 60`), extracts:
  - `glintr100` match embedding (computed on **grayscale-normalized** aligned crop, adapted from `colorize_pictures_v2/colorize/pipeline/faces.py`)
  - `w600k_r50` swap embedding
  - `1k3d68` 3D pose (`yaw, pitch, roll`)
  - Canonical grain-stripped sharpness (`112×112` -> `3×3` Gaussian `sigma=0.8` -> central `80×80` Laplacian variance)
- **Greedy Agglomerative Clustering with Transitive Cannot-Link:** Two faces appearing in the same still photograph can **never** merge (directly or transitively). Merges valid pairs with average-linkage cosine $\ge 0.45$; surfaces `0.35–0.45` pairs (or collision-blocked pairs) as `maybe_same` alerts; flags intra-cluster outliers whose leave-one-out similarity to cluster medoid `< 0.50`.
- **Intra-Gallery Calibration Stats:** Stores `intra_sim_mean`, `intra_sim_min`, and `nearest_other_person_sim` per person to calibrate the 0–100% Likeness Score.
- **Clothing Reference Palette:** Uses SAM 2.1 / BiSeNet torso segmentation minus skin/hair masks to extract a 3-component LAB GMM palette per person (anchoring garment colors during non-face reconstruction).
- **Caching:** Keyed by folder path + file `(relpath, size, mtime)` hash in `OUTPUT_DIR/_faces/galleries/<hash8>/` so re-opening the same wedding folder is near-instant!

#### Stage 1: Probe, SAR Normalization & Source-Aware Clean (`s1_clean.py`)
- Probes exact resolution, SAR, rational FPS, color space (pinning BT.601 if untagged), scene cuts (`scdet`), and duplicate-frame cadence (`>= 95%` exact-duplicate verification rule).
- Extracts the requested section `[start_sec, end_sec]` with `context_pad` (default `2.0 s` before/after when available, anchored to global phase if `decimate` is active, trimmed back precisely to `[start_sec, end_sec]` in Stage 6).
- **SAR Normalization:** Converts non-square pixels (like `parents_wedding_2nd_copy.mp4`'s `1.066667`) to square pixels (`setsar=1`) first, recording the exact display dimensions.
- **Source Presets:**
  - **`tape` (default for converted video tapes):** Optional mild deblocking & motion-compensated 3-frame chroma (`a*/b*`) denoise (kills VHS/Hi8 chroma crawl without `hqdn3d` ghosting), optional gentle stabilization (off by default unless user enables), neutral tone preserved.
  - **`super8`:** Global cadence decimate (`auto`), per-scene 2-pass `vidstab` (`smoothing=4`) + fixed inset crop (`stabilize_crop_px: 16`), symmetric motion-compensated 1-frame dark+bright dust removal + 3-frame chroma denoise, deflicker.
- **Strict `2.0x` Coordinate Lock:** Derives `clean_1x.mov` (10-bit ProRes 422 HQ) and `clean.mov` (`2 * W_1x`, `2 * H_1x`, Lanczos + `cas=0.4`) from the exact same normalized stream so coordinates lock by `2.000000x`.

#### Stage 2 & 3: Dual Detection & Bidirectional Tracking (`s2_detect.py`, `s3_track.py`)
- **Stage 2:** `SCRFD-10G` (`det_size: 1600`, `score >= 0.15`) + `YOLOv8m-face` (`score >= 0.15`), class-agnostic NMS (`iou: 0.50`), canonical sharpness per detection.
- **Stage 3:**
  - Quarter-res `cv2.phaseCorrelate` `(dx, dy)` pan compensation per frame pair.
  - Forward ByteTrack (`>= 0.50`, then `0.15–0.50` rescue chains `>= 5` frames).
  - **Backward Track Extension & Reconciliation (Carbon Bug 1 fix):** Propagates Kalman state backward from `t_start - 1` toward `scene_start`; runs reverse rescue scan and **unions** overlapping tracks with median `IoU >= 0.60` (never duplicates a face).
  - `1k3d68` 3D pose (`yaw, pitch, roll`) + Eye Aspect Ratio (`ear`) for blink protection.
  - Conservative within-scene fragment merge (`gap <= 30`, `glintr100` cosine `>= 0.50`).
  - `raft_small` (MPS) / `DIS` (CPU) flow gap fill (`<= 10` frames, forward-backward `< 2.0 px`).
  - Confidence-weighted `M_smooth` similarity transform smoothing (window 9, reset at cuts).
  - Relative (`> 40%` drop vs track median) + Absolute (`> 30%` below expected unoccluded yaw area) visibility check via `ParseNet AND NOT xseg_occluder`.

#### Stage 4: Track Identification & Explicit Photo Attribution (`s4_identify.py`, `attribution.py`)
- Picks up to `top_k: 5` frames per track (`face_w >= 40 px`, spaced `>= 15` frames apart), weighted by `sharpness * det_score * max(0.2, cos(yaw))`; drops outliers `< 0.45` to medoid; matches against gallery (`best_sim >= 0.30` and `best_sim - runner_up >= 0.08` excluding `maybe_same`); enforces same-frame person exclusivity; within-scene non-chaining Re-ID (`reid_min_sim: 0.40`).
- **Emits `attribution.json` (Powering the Verification UI):**
  For every matched person $p$ appearing in this video section:
  - `person_id`, `display_name`, `tracks` (with start/end timecodes, frame counts, match scores, best video crop refs)
  - `source_photos`: exact ordered list of still photos `[{photo_path, filename, face_idx, yaw, pitch, sharpness, weight_in_swap_vector, included: true}]` contributing to person $p$'s identity vector, plus `closest_still_per_track`
  - Human-readable summary string:  
    `"Taking faces of Yossi (3 tracks, 14.2s) from 5 photos: IMG_0012.jpg, IMG_0019.jpg, IMG_0034.jpg, IMG_0041.jpg, IMG_0058.jpg"`
  - Any user exclusion of photo `B` in the Verification UI immediately recomputes person $p$'s `match_vector` and `swap_vector` from the remaining photos in `< 0.5 s` (no model re-run needed since per-still embeddings are cached!).

#### Stage 5: Face Restoration, Redrawing & Likeness Safety Gate (`s5_restore.py`, `likeness.py`)
1. **Pre-Enhancement Crop Conditioning (adapted from `colorize_pictures_v2`):**
   - `clean_lines()` (`faceref.py`): removes thin bright/dark scratches in face crop.
   - `clean_lower_face()` (`face_detail.py`): NLM denoise feathered only below eyes (`y >= 295` in 512 FFHQ space) so grain/noise never turns into phantom stubble/beard.
   - `mouth_evidence()` (`face_detail.py`): horizontal/vertical Sobel energy ratio `gy² / gx²` over `MOUTH_BOX`; attenuates mouth blend when `<= 1.10` so blurred/bearded mouths don't invent phantom teeth.
2. **Two Complementary Face Restoration Engines:**
   - **Default Per-Frame Track Engine:** `HyperSwap-256` (or `InSwapper-128`, chosen in M0 spike) using the person's verified `w600k_r50` swap vector (excluding any photos unchecked by the user) → pre-conditioned `CodeFormer` (`fidelity: 0.80–0.88`) or `GFPGAN v1.4` → motion- & EAR-blink-gated 3-tap temporal filter `[0.2, 0.6, 0.2]`.
   - **Opt-In Hero Close-Up Redraw Engine (inspired by `colorize_pictures_v2/colorize/faceref/`):**
     - Available per track as **"Hero Redraw (PuLID-FLUX + LivePortrait)"** for emotionally important close-ups where swap+CodeFormer misses likeness or the input face is extremely blurry.
     - Runs the isolated two-process 8-bit `FLUX.1-dev` + `PuLID v0.9.1` + `jasperai/Flux.1-dev-Controlnet-Upscaler` runner on the track's sharpest frontal keyframe (with color-video prompt & full RGB + clamped LAB match instead of B&W luma-only), optionally showing 2 candidate seeds for user selection, then drives all other frames of that track via **LivePortrait** motion retargeting (~30 ms/frame, zero diffusion flicker!).
3. **Post-Enhancement Grayscale-Normalized Likeness Score (0–100%) & Safety Gate:**
   - Computes `s_mean` (`likeness_ref`), `s_pose` (vs closest-yaw included still photo), `s_eff = max(s_mean, 0.5*s_mean + 0.5*s_pose)`, `s_scan` (`likeness_scan` vs original video crop), impostor margin `margin_imp`, and `delta_gain`.
   - Maps to calibrated `0–100%` Likeness Score anchored at `L=50` (`restore_min_sim = 0.35`) and `L=95` (`clip(intra_sim_mean, 0.62, 0.78)`):
     - `85–100%`: High Likeness · `70–84%`: Good · `50–69%`: Borderline (flagged for triage) · `0–49%`: Rejected (original cleaned frame kept, 4-frame alpha ramp, 1–2 frame dip bridging; whole track cancelled if `> 30%` fail).
4. **Paste-Back & Scene Integration:**
   - `ParseNet AND NOT xseg_occluder` mask modulated by `mouth_evidence` + `eye_g` eyeglasses rim protection.
   - Temporally smoothed (5-frame) clamped LAB skin match `[0.7, 1.4]` + low-frequency `L*` shading lock (`faceblend.relight` when non-face remake is enabled, else source `L*` lock).
   - **Frame-Space Absolute MTF + Directional Motion Blur PSF (Carbon Bug 2 fix):** $\sigma_{\text{crop}} = \sigma_{\text{frame}} \cdot (512 / w_{\text{face}})$ plus directional motion kernel when track speed $> 2.0$ px/frame (relaxed automatically toward the remade collar sharpness when `seedvr2_video`/`keyframe_remake` sharpened the surrounding frame!).

#### Stage 6: Final Encode & Provenance (`s6_encode.py`)
- Trims back `context_pad` to exact requested `[start_sec, end_sec]`.
- Applies optional single-pass grade & subtle grain (preset-aware: off/minimal for `tape`, archival curves+grain for `super8`).
- Writes:
  - `master.mov` (ProRes 422 HQ 10-bit, lossless-quality input for `clean-audio-export`)
  - `preview.mp4` (`h264_videotoolbox`, high-bitrate, faststart — for instant 60 fps scrubbing in Edit & Loupe)
  - `likeness_report.json`, `attribution.json`, `master.params.json` (full provenance: exact stills used, exclusions, scores, models, hashes).

---

### 4.3 Integration with `project.json`, `Program` Player & `export.py`

Mirrors `Clip.audio` (`ClipAudio`) with zero breaking changes to existing projects (`schema: 1` stays backward-compatible):

```ts
export interface ClipVideo {
  file: string;          // absolute path to master.mov (for export.py)
  preview: string;       // absolute path to preview.mp4 (for Edit Program player)
  run_id: string;        // links to OUTPUT_DIR/_faces/runs/<run_id> (attribution, likeness, tracks)
  start_sec: number;     // source time where this restored stretch starts
  duration_sec: number;  // length of the restored stretch
  label?: string;        // e.g., "9m55s-10m55s · faces + remake (89%)"
}

export interface Clip {
  // ...existing fields...
  audio: ClipAudio | null;
  video?: ClipVideo | null; // absent/null: play/export original source picture
}
```

- **Orthogonal Audio & Video:** A clip can independently use original or cleaned audio (`clip.audio`) AND original or face-restored video (`clip.video`). Cleaning audio never overwrites `clip.video`; cleaning faces never overwrites `clip.audio`.
- **Edit Playback (`gui/src/lib/program.ts`):** When `clip.video` is set, `Program` points `<video>` to `/media/faces/preview?run=<run_id>` with media seek offset `(clip.in_sec - clip.video.start_sec) + (t - p.start)`.
- **Export (`video_audio_cleaner/export.py`):**
  - `plan()`: if any clip has `c.get("video")`, adds `"restored video clips need re-encoding"`.
  - `video_graph()`: if `c.get("video")` has `file`, adds `c["video"]["file"]` at offset `c["in_sec"] - c["video"]["start_sec"]` (applying clip framing/zoom & canvas scaling identically to normal clips).
  - `audio_graph()`: continues reading source audio from `source_of(project, c)["path"]` (or `c["audio"]["file"]`) — completely unaffected!

---

## 5. UI / UX Design (Svelte 5 — Integrated into Edit)

> **Mandatory Frontend Gate:** Before writing any Svelte/HTML/CSS UI code, consult `modern-web-guidance` skill for native `<dialog>`/modals, darkroom inspection contrast, data tables, accessible tabs/toggles, and focus management.

1. **Edit Workspace Entry Points (`Editor.svelte`, `VideoStrips.svelte`):**
   - **Source viewer (`markControls`):** Add **"Clean faces…"** button next to *"Clean this stretch…"* whenever a range is marked.
   - **Clip inspector:** Add a **Picture / Faces** row (paralleling the **Subtitles** row):
     - Status badge: `Original picture` or `Restored · Yossi (91%), Rachel (88%) · Remake`
     - Dropdown to switch between `Original picture` and any covering restored video version
     - Buttons: **"Clean faces…"** (or **"Clean again…"**), **"Review faces & photos…"** (opens Loupe/Attribution), **"Delete version"**
   - **Source strip & scrubber:** Display face-restored stretches as a subtle distinct bar below/beside the green audio-cleaned bars.
2. **`CleanFacesModal.svelte` (Setup & Launch Analyze):**
   - Displays selected source + time range (e.g., `parents_wedding_2nd_copy.mp4 · 09:55 – 10:55 (1m 00s)`).
   - **Reference Photos Folder picker:** Defaults to `project.face_gallery.stills_dir` if already set (with "Change folder…"), or lets user pick via native Finder dialog / `FolderBrowser.svelte` (showing photo count, e.g., *"42 photos found"*).
   - **Source Type:** `Video Tape / Digital Transfer` (default) vs `Super-8 Film`.
   - **Non-Face Frame Reconstruction:** `Video Super-Res (SeedVR2)` (Recommended) / `Keyframe Remake (FLUX.3 + Flow)` / `Off (Faces Only)`, plus optional **Scene details prompt** (e.g., *"white lace wedding dress, dark suit"*).
   - Primary button: **"Analyze & Match Faces"** (runs Phase 1 in `JobQueue` `"ml"` lane; streams live progress).
3. **`AttributionReviewModal.svelte` (Mandatory Verification Before Render):**
   - Opens automatically when Analyze finishes (or anytime via *"Review & Render"* on an analyzed run).
   - **Top Alert Banner:** Surfaces `maybe_same` photo clusters (side-by-side faces + 1-click **Merge** / **Keep Separate**) and outlier photo warnings.
   - **Explicit Attribution Cards (one per detected person in this section):**
     - Clear header: **`Taking faces of [Yossi ✎] (3 tracks · 14.2 s) from 5 photos:`**
     - Horizontal strip of **Matched Video Keyframes** → **Source Still Photos** (filename badge e.g. `IMG_0012.jpg`, face crop, yaw angle, sharpness, include/exclude checkbox, click to view full still photo with box).
     - Policy control: `Restore` | `Label only` | `Skip`.
   - **Track List (expandable):** Every track in the section with timecode (`09:58–10:04`), assigned person dropdown, `Skip` checkbox, and opt-in **`Hero PuLID-FLUX + LivePortrait`** toggle for close-ups.
   - Footer: Estimated render time + primary button **"Confirm & Render Section"**.
4. **`FaceLoupeModal.svelte` (Post-Render Quality & Likeness Inspection):**
   - **Summary Strip:** Per-person cards with Mean & P10 **Likeness Score (0–100%)**, restored coverage %, and exact still photo count/list (*"Restored from IMG_0012.jpg, IMG_0019.jpg…"*).
   - **Synchronized Before/After Player:** Toggle `Original` | `Restored` | `Interactive Wipe Slider`, frame stepping (`←`/`→`), SVG track box + Likeness pill overlay.
   - **Tri-Crop Loupe (512×512):** `(1) Original Crop` | `(2) Restored Crop (Likeness badge, s_eff, s_scan, +gain)` | `(3) Closest-Yaw Still Photo (filename + yaw delta)`.
   - **Likeness Sparkline & Triage Queue:** Interactive SVG sparkline across track frames (red threshold line at 50%), 1-click filters for `Borderline (50–69%)` and `Rejected (<50%)`, plus 1-click **"Re-render with Override"** (e.g., exclude a photo, skip a track, or upgrade a close-up to Hero PuLID).

---

## 6. Ordered Build Milestones & Verification Gates

| Milestone | Scope | Verification Gate |
| :--- | :--- | :--- |
| **M0: Environment Setup & Real-Footage Spike (`Parents wedding` 9:55–10:55)** | Set up isolated worker venvs (`.venvs/faces`, `.venvs/mlx`, PuLID reuse), `clean-audio-faces doctor`, download/verify model weights (`CHECKSUMS.txt`), and run a **5–10 s spike** on `parents_wedding_2nd_copy.mp4` (`9:55–10:05`) + `/Users/ofir/Documents/Wedding Yossi and Rachel` comparing: (a) `HyperSwap-256` vs `InSwapper-128`, `CodeFormer` vs `GFPGAN v1.4`, + 1 `PuLID-FLUX + LivePortrait` hero close-up; (b) `Off` vs `SeedVR2-3B multi-frame` vs `FLUX.3 Keyframe Remake + Flow`. | Present visual contact sheets + side-by-side clips + timings (`s/frame`, peak RAM, swap, flicker, Likeness Scores) to lock optimal default engines before full build. |
| **M1: Core Package, Schemas, Cache, Timeline & Synthetic Fixtures** | `video_audio_cleaner/faces/` (`config.py`, `cache.py`, `timeline.py`, `color.py`, `likeness.py`, `attribution.py`, `workers/guard.py`) + deterministic `tests/fixtures/synthetic_faces.py`. | `pytest` passes hash invalidation, kill/resume, SAR normalization, grayscale-invariant likeness calibration, wrong-person rejection, and swap guard tests. |
| **M2: Stages 0–4 (Gallery, Clean, Detect, Track, Identify + Attribution)** | Implement `s0_gallery`, `s1_clean` (`tape`/`super8` + SAR + 2.0x lock), `s2_detect`, `s3_track` (bidirectional union, `1k3d68`, RAFT/DIS, `M_smooth`, visibility), `s4_identify` + `attribution.json`, and `clean-audio-faces analyze`. | Unit & integration tests pass (zero duplicate forward/backward tracks, transitive cannot-link enforced, exact 2.0x lock, accurate `"Taking faces of X from photos A, B, C..."` manifest). |
| **M3: Stage 5 & 6 (Face Restore, Hero PuLID+LivePortrait, Likeness Gate, Encode)** | Implement `s5_restore` (`clean_lines`/`clean_lower_face`/`mouth_evidence`, swap+enhance, 3-tap EAR filter, opt-in PuLID→LivePortrait, Likeness Gate, `ParseNet&NOT-xseg`+`eye_g`, frame-space MTF+motion PSF) & `s6_encode`. | End-to-end `clean-audio-faces render` produces `master.mov`, `preview.mp4`, `likeness_report.json`; rejects injected wrong-person vectors (`L < 50%`). |
| **M4: Stage 4b Non-Face Reconstruction (`SeedVR2` Multi-Frame + `FLUX` Keyframe Remake)** | Implement `mlx_worker.py` + `s4b_nonface.py` (`seedvr2_video` with L*/DIS/clothing-GMM guards AND `keyframe_remake` with FLUX.3/FLUX.2 + bidirectional optical-flow propagation + `faceblend.relight` / `touch_up`). | Benchmark gate on test clip: clean clothes/backgrounds, low flicker, zero geometry drift `> 1.5 px`, natural face lighting integration, swap `< 10 GB`. |
| **M5: Backend API, `JobQueue`, `Clip.video` & `export.py` Integration** | Add `/api/faces/*` routes, `/media/faces/*` crop & HTTP 206 video endpoints, `commands.py`/`jobs.py`/`library.py`/`storage.py` integration, and `Clip.video` support in `export.py` + `edit.ts` + `program.ts`. | `pytest` API & export tests pass: clip with BOTH cleaned `clip.audio` and restored `clip.video` exports cleanly with exact A/V sync; existing audio-only projects unaffected. |
| **M6: Svelte 5 Edit UI (`CleanFacesModal`, `AttributionReviewModal`, `FaceLoupeModal`)** | Run `modern-web-guidance` first; build Edit buttons/inspector row, Source strip indicators, Folder picker, **Verification & Attribution Board**, and **Likeness & Before/After Loupe**. | `npm run check`, `npm test` (vitest), `npm run build` clean; Playwright E2E tests pass (0 console/page errors) covering stretch mark → stills pick → attribution verify → render → loupe → timeline playback. |
| **M7: Full 60s Real-Footage Acceptance Run (`Parents wedding` 9:55–10:55)** | Run full pipeline on `Parents wedding` `9:55–10:55` with `/Users/ofir/Documents/Wedding Yossi and Rachel`, inspect attribution sheet & Likeness Loupe, export combined clip, tune any edge cases. | Clean 60 s output in Edit & exported MP4 with verified identities, sharp clothes/non-faces, and full provenance report. |

---

## 7. Confirmed Decisions

1. **Test Stills Folder Path:** `/Users/ofir/Documents/Wedding Yossi and Rachel` (single folder).
2. **Non-Face Reconstruction Spike (M0):** Benchmark **both** `SeedVR2-3B` multi-frame and `FLUX.3` Keyframe Remake + Optical-Flow Propagation on a 5–10 s slice of `Parents wedding` (`9:55–10:55`) before locking defaults.
3. **Human Verification Gate:** **Always pause after Analyze** so the user explicitly verifies *"Taking faces of X from photos A, B, C…"* (with photo crops, filenames, merge/split, and photo include/exclude checkboxes) before triggering Render.
4. **Model & Environment Cache Reuse:** Reuse `~/.cache/huggingface` and `colorize_pictures_v2`'s PuLID environment (`~/.cache/colorize/pulid`) whenever available to avoid re-downloading ~40 GB of weights.
5. **Default Preset & Output Resolution for Converted Tapes (`tape`):** Preserve natural tape colors (no Super-8 curves or heavy film grain) and render restored stretches at **2× resolution (`~1440p`)** so zoomed clips and 1080p/1440p exports stay crisp.
