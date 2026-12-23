<script lang="ts">
  // Export a single scene/stretch as a share-ready compressed MP4 (WhatsApp, Google Photos, or High Quality),
  // combining revamped HD / HD+Faces video + selected cleaned voice + optional burned-in RTL/BiDi subtitles.
  import { untrack } from "svelte";
  import { api, media, type Job, type Output, type SceneExport, type SceneExportEstimate, type Source, type VideoRevamp } from "../lib/api";
  import { revampLabel } from "../lib/edit";
  import { versionName } from "../media/pieces";
  import { loadPref, savePref } from "../lib/prefs";
  import { loadLibrary, queued, reportError, toast } from "../lib/state.svelte";
  import { formatClock, formatDuration } from "../lib/time";

  let {
    source,
    startSec,
    endSec,
    initialRevampId = null,
    initialCleanedFile = null,
    initialSubMode = "none",
    initialSubLang = null,
    revamps = [],
    cleanedOutputs = [],
    exportedScenes = [],
    onopensubtitles,
    onqueued,
    onclose,
  }: {
    source: Source;
    startSec: number;
    endSec: number;
    initialRevampId?: string | null;
    initialCleanedFile?: string | null;
    initialSubMode?: "none" | "burn" | "soft" | "both";
    initialSubLang?: "mixed" | "he" | "en" | null;
    revamps?: VideoRevamp[];
    cleanedOutputs?: Output[];
    exportedScenes?: SceneExport[];
    onopensubtitles?: () => void;
    onqueued?: (job: Job) => void;
    onclose: () => void;
  } = $props();

  const dur = $derived(Math.max(0.1, endSec - startSec));
  const defaultTitle = $derived(`${source.name.replace(/\.[^.]+$/, "")} ${formatClock(startSec, false).replace(/:/g, "m")}s-${formatClock(endSec, false).replace(/:/g, "m")}s`);

  let title = $state("");
  let revampId = $state<string>(untrack(() => initialRevampId ?? "__original"));
  let cleanedFile = $state<string>(untrack(() => initialCleanedFile ?? "__original"));
  let preset = $state<"whatsapp" | "balanced" | "high">(loadPref("sceneExport.preset", "whatsapp"));
  let codec = $state<"h264" | "hevc">(loadPref("sceneExport.codec", "h264"));
  let maxMbChoice = $state<string>(loadPref("sceneExport.maxMb", "auto"));
  let subMode = $state<"none" | "burn" | "soft" | "both">(untrack(() => initialSubMode));
  let subLang = $state<"mixed" | "he" | "en">(untrack(() => initialSubLang ?? loadPref("sceneExport.subLang", "mixed")));
  let normalizeAudio = $state<boolean>(loadPref("sceneExport.normalize", true));
  let fadeEnabled = $state<boolean>(loadPref("sceneExport.fade", true));

  let estimate = $state<SceneExportEstimate | null>(null);
  let loadingEst = $state(false);
  let busy = $state(false);
  let previewPath = $state<string | null>(null);

  const maxMb = $derived(maxMbChoice === "auto" ? null : Number(maxMbChoice));
  const selectedRevamp = $derived(revampId === "__original" ? null : (revamps.find((r) => r.id === revampId) ?? null));
  const selectedCleaned = $derived(cleanedFile === "__original" ? null : (cleanedOutputs.find((o) => o.file === cleanedFile) ?? null));

  const subCounts = $derived(estimate?.subtitles ?? { mixed: 0, en: 0, he: 0 });
  const totalSubs = $derived(Math.max(subCounts.mixed, subCounts.en, subCounts.he));
  const activeSubCount = $derived(subCounts[subLang] ?? 0);

  let reqToken = 0;
  $effect(() => {
    const token = ++reqToken;
    const p = preset;
    const c = codec;
    const cap = maxMb;
    const rid = revampId === "__original" ? null : revampId;
    const cfile = cleanedFile === "__original" ? null : cleanedFile;
    loadingEst = true;
    api.sceneExportEstimate({
      source_id: source.id,
      start_sec: startSec,
      end_sec: endSec,
      preset: p,
      codec: c,
      max_mb: cap,
      revamp_id: rid,
      cleaned_output: cfile,
    })
      .then((res) => {
        if (token !== reqToken) return;
        estimate = res;
      })
      .catch((e) => {
        if (token === reqToken) reportError(e);
      })
      .finally(() => {
        if (token === reqToken) loadingEst = false;
      });
  });

  function pickPreset(next: "whatsapp" | "balanced" | "high") {
    preset = next;
    savePref("sceneExport.preset", next);
    if (next !== "whatsapp" && maxMbChoice !== "auto") {
      maxMbChoice = "auto";
      savePref("sceneExport.maxMb", "auto");
    }
  }

  function formatBytes(b: number): string {
    if (b < 1024 * 1024) return `${Math.round(b / 1024)} KB`;
    return `${(b / (1024 * 1024)).toFixed(1)} MB`;
  }

  async function submitExport() {
    savePref("sceneExport.preset", preset);
    savePref("sceneExport.codec", codec);
    savePref("sceneExport.maxMb", maxMbChoice);
    savePref("sceneExport.subLang", subLang);
    savePref("sceneExport.normalize", normalizeAudio);
    savePref("sceneExport.fade", fadeEnabled);
    busy = true;
    try {
      const job = await api.submit({
        type: "export_scene",
        source_id: source.id,
        start_sec: startSec,
        end_sec: endSec,
        title: title.trim() || defaultTitle,
        preset,
        codec,
        max_mb: maxMb,
        revamp_id: selectedRevamp?.id ?? null,
        cleaned_output: selectedCleaned?.file ?? null,
        subtitle_lang: subMode !== "none" && activeSubCount > 0 ? subLang : null,
        subtitle_mode: subMode !== "none" && activeSubCount > 0 ? subMode : "none",
        normalize_audio: normalizeAudio,
        fade_sec: fadeEnabled ? 0.3 : 0.0,
      });
      queued(job);
      toast(`Exporting scene (${estimate?.preset_label ?? preset}) — check Jobs for Reveal in Finder when done.`);
      onqueued?.(job);
      onclose();
    } catch (e) {
      reportError(e);
    } finally {
      busy = false;
    }
  }

  async function copyPath(path: string) {
    try {
      await navigator.clipboard.writeText(path);
      toast(`Copied path: ${path}`);
    } catch (e) {
      reportError(e);
    }
  }

  async function removeExported(se: SceneExport) {
    try {
      await api.deleteSceneExport(se.id);
      if (previewPath === se.path) previewPath = null;
      await loadLibrary();
      toast(`Moved ${se.file} to _trash.`);
    } catch (e) {
      reportError(e);
    }
  }
</script>

<div class="col wrap">
  <div class="row head-meta">
    <span class="chip">{formatClock(startSec)}–{formatClock(endSec)} ({formatDuration(dur)})</span>
    <span class="faint small">Saves into <code>scenes/</code> inside your library folder</span>
    {#if exportedScenes.length}
      <button type="button" class="small" onclick={() => api.reveal(exportedScenes[0].path).catch(reportError)}
              title="Open Finder at the most recently exported scene">
        Reveal in Finder
      </button>
      <button type="button" class="small" onclick={() => copyPath(exportedScenes[0].path)}
              title="Copy path to clipboard: {exportedScenes[0].path}">
        Copy path
      </button>
    {/if}
  </div>

  <label class="field">
    <span>Scene title (filename)</span>
    <input type="text" bind:value={title} placeholder={defaultTitle} />
  </label>

  <div class="row wrap-row">
    <label class="field grow">
      <span>Picture</span>
      <select bind:value={revampId}>
        <option value="__original">Original video</option>
        {#each revamps as r (r.id)}
          <option value={r.id}>{r.anchored_faces ? "HD+Faces" : "Revamped HD"} · {revampLabel(r)} ({r.width}×{r.height})</option>
        {/each}
      </select>
    </label>
    <label class="field grow">
      <span>Sound</span>
      <select bind:value={cleanedFile}>
        <option value="__original">Original sound</option>
        {#each cleanedOutputs as o (o.file)}
          <option value={o.file}>Cleaned · {versionName(o)} ({o.window ? `${formatClock(o.window.actual_start_sec, false)}–${formatClock(o.window.actual_start_sec + (o.window.actual_duration_sec ?? 0), false)}` : ""})</option>
        {/each}
      </select>
    </label>
  </div>

  {#if selectedCleaned && estimate && estimate.cleaned_coverage_sec > 0 && estimate.cleaned_coverage_sec < dur - 0.5}
    <div class="notice warn small">
      Cleaned voice covers <strong>{Math.round(estimate.cleaned_coverage_sec)} of {Math.round(dur)} s</strong> — the rest of the scene will seamlessly crossfade to original sound.
    </div>
  {:else if selectedCleaned && estimate && estimate.cleaned_coverage_sec <= 0.1}
    <div class="notice warn small">
      Selected cleaned audio does not overlap this stretch — original sound will be used instead.
    </div>
  {/if}

  <div class="col preset-sec">
    <span class="dim small">Sharing preset</span>
    <div class="preset-grid">
      {#each [
        { id: "whatsapp", title: "WhatsApp / Messaging", sub: "720p · fast send (~12–20 MB / 2 min)" },
        { id: "balanced", title: "Google Photos", sub: "1080p · balanced (~35–50 MB / 2 min)" },
        { id: "high", title: "High Quality", sub: "Native HD · archive / TV" },
      ] as p (p.id)}
        <button type="button" class="preset-card col" class:on={preset === p.id}
                onclick={() => pickPreset(p.id as "whatsapp" | "balanced" | "high")}>
          <strong>{p.title}</strong>
          <span class="faint tiny">{p.sub}</span>
        </button>
      {/each}
    </div>
    {#if preset === "whatsapp"}
      <div class="row cap-row small">
        <span class="dim">Max file size cap:</span>
        {#each [["auto", "Auto (best 720p)"], ["16", "≤ 16 MB"], ["64", "≤ 64 MB"], ["100", "≤ 100 MB"]] as [val, lbl]}
          <button type="button" class="small" class:primary={maxMbChoice === val}
                  onclick={() => { maxMbChoice = val; savePref("sceneExport.maxMb", val); }}>{lbl}</button>
        {/each}
      </div>
    {/if}
  </div>

  <div class="card col sub-box">
    <div class="row">
      <strong class="small">Subtitles</strong>
      {#if totalSubs > 0}
        <span class="chip ok">{totalSubs} lines in this stretch</span>
      {:else}
        <span class="faint small">None generated for this stretch yet</span>
      {/if}
      <span class="spacer"></span>
      {#if onopensubtitles}
        <button type="button" class="small" onclick={onopensubtitles}>
          {totalSubs > 0 ? "Review / edit subtitles…" : "Generate subtitles…"}
        </button>
      {/if}
    </div>
    {#if totalSubs > 0}
      <div class="row cap-row small">
        <button type="button" class="small" class:primary={subMode === "none"} onclick={() => (subMode = "none")}>
          No subtitles
        </button>
        {#if estimate?.can_burn_subtitles !== false}
          <button type="button" class="small" class:primary={subMode === "burn"} onclick={() => (subMode = "burn")}
                  title="Burn subtitles into the picture so they always show on WhatsApp & phones">
            Burn into video (WhatsApp)
          </button>
          <button type="button" class="small" class:primary={subMode === "both"} onclick={() => (subMode = "both")}>
            Burn + soft track
          </button>
        {/if}
        <button type="button" class="small" class:primary={subMode === "soft"} onclick={() => (subMode = "soft")}
                title="Attach as a toggleable subtitle track (not shown by WhatsApp)">
          Soft track only
        </button>
      </div>
      {#if subMode !== "none"}
        <label class="field">
          <span>Subtitle language</span>
          <select bind:value={subLang}>
            <option value="mixed">Mixed / spoken ({subCounts.mixed} lines)</option>
            <option value="he">Hebrew ({subCounts.he} lines)</option>
            <option value="en">English ({subCounts.en} lines)</option>
          </select>
        </label>
      {:else}
        <span class="faint tiny">Subtitles will not be added to this MP4 (handy if they aren't finished yet).</span>
      {/if}
    {/if}
  </div>

  <div class="row wrap-row checks small">
    <label class="row chk"><input type="checkbox" bind:checked={fadeEnabled} /> Short fade-in / fade-out (0.3 s)</label>
    <label class="row chk"><input type="checkbox" bind:checked={normalizeAudio} /> Normalize volume (-16 LUFS)</label>
    <label class="row chk" title="HEVC/H.265 is ~30% smaller for Google Photos & Apple devices, while H.264 plays everywhere including older WhatsApp/browsers">
      <input type="checkbox" checked={codec === "hevc"} onchange={(e) => (codec = (e.target as HTMLInputElement).checked ? "hevc" : "h264")} />
      Smaller HEVC (H.265)
    </label>
  </div>

  <div class="row foot">
    <span class="small dim">
      {#if estimate}
        Est. <strong>~{estimate.est_mb} MB</strong>{estimate.capped ? ` (capped ≤ ${estimate.max_mb} MB)` : ""} · {estimate.width}×{estimate.height} · {codec.toUpperCase()}
      {:else if loadingEst}
        Estimating…
      {/if}
    </span>
    <span class="spacer"></span>
    <button type="button" onclick={onclose}>Cancel</button>
    <button type="button" class="primary" disabled={busy} onclick={submitExport}>
      {busy ? "Starting…" : "Export scene MP4"}
    </button>
  </div>

  {#if exportedScenes.length}
    <details class="exported-list" open>
      <summary class="small dim">Exported scenes for this video ({exportedScenes.length})</summary>
      <div class="col se-items">
        {#each exportedScenes as se (se.id)}
          <div class="row se-row">
            <div class="col grow">
              <span class="small"><strong>{se.title}</strong> <span class="faint">· {formatClock(se.start_sec, false)}–{formatClock(se.end_sec, false)}</span></span>
              <span class="tiny faint">
                {se.preset_label} · {se.width}×{se.height} · {formatBytes(se.size)} · {se.picture_label} · {se.audio_label}
                {#if se.subtitle_mode && se.subtitle_mode !== "none"} · Subtitles ({se.subtitle_mode}, {se.subtitle_lang}){/if}
              </span>
            </div>
            <button type="button" class="small" onclick={() => (previewPath = previewPath === se.path ? null : se.path)}>
              {previewPath === se.path ? "Hide" : "Play"}
            </button>
            <button type="button" class="small" onclick={() => api.reveal(se.path).catch(reportError)}>Reveal</button>
            <button type="button" class="small" onclick={() => copyPath(se.path)} title="Copy path: {se.path}">Copy path</button>
            <button type="button" class="small danger" onclick={() => removeExported(se)}>Delete</button>
          </div>
        {/each}
      </div>
      {#if previewPath}
        <!-- svelte-ignore a11y_media_has_caption -->
        <video class="preview-vid" src={media.file(previewPath)} controls autoplay playsinline></video>
      {/if}
    </details>
  {/if}
</div>

<style>
  .wrap { gap: 11px; min-width: min(640px, 92vw); }
  .head-meta { gap: 8px; flex-wrap: wrap; }
  .wrap-row { gap: 10px; flex-wrap: wrap; }
  .grow { flex: 1; min-width: 220px; }
  .field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--text-dim); }
  .field input[type="text"], .field select { width: 100%; }
  .preset-sec { gap: 6px; }
  .preset-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
  .preset-card {
    text-align: left;
    padding: 8px 10px;
    gap: 3px;
    border-radius: var(--radius);
    border: 1px solid var(--border);
    background: var(--bg-raised);
  }
  .preset-card.on {
    border-color: var(--accent);
    background: color-mix(in srgb, var(--accent) 16%, var(--bg-raised));
  }
  .cap-row { gap: 6px; flex-wrap: wrap; align-items: center; }
  .sub-box { padding: 8px 10px; gap: 8px; }
  .notice { padding: 6px 10px; border-radius: var(--radius); border: 1px solid color-mix(in srgb, var(--warn) 45%, var(--border)); background: color-mix(in srgb, var(--warn) 10%, var(--bg-raised)); }
  .checks { gap: 14px; }
  .chk { gap: 5px; cursor: pointer; }
  .foot { padding-top: 8px; border-top: 1px solid var(--border); gap: 8px; }
  .exported-list { border-top: 1px solid var(--border); padding-top: 8px; }
  .exported-list summary { cursor: pointer; user-select: none; }
  .se-items { gap: 6px; margin-top: 8px; max-height: 200px; overflow: auto; }
  .se-row { gap: 6px; padding: 5px 8px; background: var(--bg-raised); border: 1px solid var(--border); border-radius: var(--radius); }
  .preview-vid { width: 100%; max-height: 280px; margin-top: 8px; background: #000; border-radius: var(--radius); }
  .small { font-size: 12px; }
  .tiny { font-size: 10.5px; }
</style>
