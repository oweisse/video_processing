<script lang="ts">
  // Modal dialog for starting a FlashVSR v1.1 video revamp job with live time & resource estimate.
  import { onMount, untrack } from "svelte";
  import { api, type Job, type RevampEstimate, type Source } from "../lib/api";
  import { ltr } from "../lib/bidi";
  import { loadPref, savePref } from "../lib/prefs";
  import { store } from "../lib/state.svelte";
  import { formatClock, formatDuration } from "../lib/time";
  import FolderBrowser from "../components/FolderBrowser.svelte";
  import Icon from "../components/Icon.svelte";

  let {
    source,
    initialStart,
    initialEnd,
    clipIndex = null,
    onclose,
    onqueued,
  }: {
    source: Source;
    initialStart: number;
    initialEnd: number;
    clipIndex?: number | null;
    onclose: () => void;
    onqueued: (job: Job) => void;
  } = $props();

  const maxDur = $derived(source.probe?.duration_sec ?? Math.max(initialEnd, initialStart + 1));

  const roundStartHalf = (t: number) => Math.max(0, Math.floor(t * 2 + 1e-6) / 2);
  const roundEndHalf = (t: number, limit: number) => Math.min(limit, Math.ceil(t * 2 - 1e-6) / 2);

  const origMax = untrack(() => source.probe?.duration_sec ?? Math.max(initialEnd, initialStart + 1));
  const origStart = untrack(() => Math.max(0, initialStart));
  const origEnd = untrack(() => Math.min(origMax, Math.max(initialStart + 0.5, initialEnd)));
  const initRoundedStart = roundStartHalf(origStart);
  const initRoundedEnd = Math.max(initRoundedStart + 1, roundEndHalf(origEnd, origMax));
  const autoRounded = Math.abs(initRoundedStart - origStart) > 0.01 || Math.abs(initRoundedEnd - origEnd) > 0.01;

  let dialogEl = $state<HTMLDialogElement | null>(null);
  let startSec = $state(initRoundedStart);
  let endSec = $state(initRoundedEnd);
  let preset = $state<"hq" | "fast">("hq");
  let stabilize = $state(true);
  let whiteBalance = $state(true);
  let blockSec = $state<number>(loadPref("revamp.blockSec", 10));
  $effect(() => {
    if (Number.isFinite(blockSec) && blockSec >= 5 && blockSec <= 60) savePref("revamp.blockSec", Math.round(blockSec));
  });
  let anchorFaces = $state(false);
  let stillsDir = $state<string>(loadPref("revamp.stillsDir", ""));
  $effect(() => {
    if (stillsDir.trim()) savePref("revamp.stillsDir", stillsDir.trim());
  });
  let browsingStills = $state(false);
  let tag = $state("");

  async function pickStillsFolder() {
    if (store.native) {
      try {
        const res = await api.pick("dir", stillsDir || "~");
        if (res.path) stillsDir = res.path;
        return;
      } catch {
        // Fall through to in-page folder browser
      }
    }
    browsingStills = true;
  }

  const effBlockSec = $derived(Math.max(5, Math.min(60, Number.isFinite(blockSec) ? Math.round(blockSec) : 10)));
  const needsStills = $derived(anchorFaces && !stillsDir.trim());
  const hasOverlappingSample = $derived(
    (source.revamps ?? []).some((r) => r.exists && r.end_sec > effStart + 0.5 && r.start_sec < effEnd - 0.5),
  );

  let estimate = $state<RevampEstimate | null>(null);
  let estimating = $state(false);
  let submitting = $state(false);
  let error = $state<string | null>(null);

  // Always round inclusively to 0.5 s edges even if the user types an arbitrary decimal.
  const effStart = $derived(roundStartHalf(Number.isFinite(startSec) ? startSec : 0));
  const effEnd = $derived(roundEndHalf(Number.isFinite(endSec) ? endSec : effStart, maxDur));
  const typedRounded = $derived(
    Number.isFinite(startSec) && Number.isFinite(endSec) &&
    (Math.abs(effStart - startSec) > 0.01 || Math.abs(effEnd - endSec) > 0.01),
  );
  const durationSec = $derived(Math.max(0, effEnd - effStart));
  const validRange = $derived(durationSec >= 1.0 && effStart >= 0 && effEnd <= maxDur + 0.25);

  onMount(() => {
    const dlg = dialogEl;
    if (!dlg) return;
    if (!dlg.open) dlg.showModal();
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      const outside = (e: PointerEvent) => {
        const r = dlg.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      };
      let pressedOutside = false;
      const onDown = (e: PointerEvent) => { pressedOutside = outside(e); };
      const onUp = (e: PointerEvent) => { if (pressedOutside && outside(e)) dlg.close(); };
      dlg.addEventListener("pointerdown", onDown);
      dlg.addEventListener("pointerup", onUp);
      return () => {
        dlg.removeEventListener("pointerdown", onDown);
        dlg.removeEventListener("pointerup", onUp);
      };
    }
  });

  // Fetch live time estimate from the server whenever the range, preset, block size, or face toggle changes.
  let estToken = 0;
  $effect(() => {
    const s = effStart;
    const d = durationSec;
    const p = preset;
    const b = effBlockSec;
    const incFaces = anchorFaces;
    if (!validRange) {
      estimate = null;
      return;
    }
    const token = ++estToken;
    estimating = true;
    const timer = setTimeout(() => {
      api.revampEstimate(source.id, s, d, p, b, incFaces)
        .then((res) => { if (token === estToken) estimate = res; })
        .catch(() => { if (token === estToken) estimate = null; })
        .finally(() => { if (token === estToken) estimating = false; });
    }, 120);
    return () => clearTimeout(timer);
  });

  async function startRevamp(ev: SubmitEvent) {
    ev.preventDefault();
    if (!validRange || submitting || estimate?.disk_ok === false || needsStills) return;
    submitting = true;
    error = null;
    try {
      const job = await api.submit({
        type: "revamp_video",
        source_id: source.id,
        start_sec: effStart,
        duration_sec: durationSec,
        preset,
        stabilize,
        white_balance: whiteBalance,
        crop_pillarbox: true,
        block_sec: effBlockSec,
        stills_dir: anchorFaces ? stillsDir.trim() : null,
        mouth_preserve: 0.42,
        tag: tag.trim() || null,
      });
      dialogEl?.close("queued");
      onqueued(job);
    } catch (e: any) {
      error = e?.message ?? String(e);
    } finally {
      submitting = false;
    }
  }

  function handleClose() {
    if (dialogEl) dialogEl.returnValue = "";
    onclose();
  }
</script>

<dialog
  bind:this={dialogEl}
  aria-labelledby="revamp-dialog-title"
  {...({ closedby: "any" } as any)}
  onclose={handleClose}
>
  <header class="dlg-head row">
    <h1 id="revamp-dialog-title">
      {clipIndex !== null ? `Revamp video · Clip ${clipIndex + 1}` : "Revamp video stretch"}
    </h1>
    <span class="spacer"></span>
    <button type="button" class="icon ghost" aria-label="Close" title="Close (Esc)" onclick={() => dialogEl?.close()}>
      <Icon name="x" />
    </button>
  </header>

  <form class="dlg-body col" onsubmit={startRevamp} novalidate>
    <div class="source-bar row">
      <span class="ellipsis strong" title={source.path}>{ltr(source.name)}</span>
      <span class="spacer"></span>
      <span class="mono faint">{formatClock(effStart)} – {formatClock(effEnd)} ({formatDuration(durationSec)})</span>
    </div>

    <p class="dim hint">
      Restores sharpness, textures, and motion using local <strong>FlashVSR v1.1</strong> video diffusion.
      When finished, you can watch a side-by-side comparison (with or without sound) and choose whether to use the revamped HD video or keep the original.
    </p>

    <div class="row range-row">
      <label class="col field">
        <span class="dim">Start (s)</span>
        <input type="number" min="0" max={Math.max(0, maxDur - 1)} step="any" bind:value={startSec} />
      </label>
      <label class="col field">
        <span class="dim">End (s)</span>
        <input type="number" min={effStart + 1} max={Math.ceil(maxDur)} step="any" bind:value={endSec} />
      </label>
      <label class="col field grow">
        <span class="dim">Optional label</span>
        <input type="text" placeholder="e.g. ceremony ring" bind:value={tag} maxlength="40" />
      </label>
    </div>
    {#if typedRounded}
      <div class="round-note small">
        Rounded inclusively to 0.5 s edges: <span class="mono">{effStart.toFixed(1)} s – {effEnd.toFixed(1)} s</span>
        ({formatClock(effStart)}–{formatClock(effEnd)}) so your full selection is covered.
      </div>
    {:else if autoRounded && Math.abs(startSec - initRoundedStart) < 0.01 && Math.abs(endSec - initRoundedEnd) < 0.01}
      <div class="round-note small">
        Rounded inclusively to 0.5 s edges (from <span class="mono">{origStart.toFixed(1)} s – {origEnd.toFixed(1)} s</span>
        → <span class="mono">{effStart.toFixed(1)} s – {effEnd.toFixed(1)} s</span>) so your full selection is covered.
      </div>
    {/if}

    <fieldset class="presets col">
      <legend class="dim">Quality</legend>
      <label class="preset-card row" class:selected={preset === "hq"}>
        <input type="radio" name="revamp-preset" value="hq" bind:group={preset} />
        <span class="col grow">
          <span class="strong">High Quality <span class="faint">(up to 1568×1216 · recommended)</span></span>
          <span class="dim small">Sharpest fabric, veil lace, hands, and close-up detail (~1.8 s/frame · ~20 GB RAM)</span>
        </span>
      </label>
      <label class="preset-card row" class:selected={preset === "fast"}>
        <input type="radio" name="revamp-preset" value="fast" bind:group={preset} />
        <span class="col grow">
          <span class="strong">Fast <span class="faint">(up to 1152×896 · ~2× faster)</span></span>
          <span class="dim small">Clean restoration for longer stretches or quick tests (~1.0 s/frame · ~16 GB RAM)</span>
        </span>
      </label>
    </fieldset>

    <div class="toggles col">
      <label class="row toggle-row">
        <input type="checkbox" bind:checked={stabilize} {...({ switch: "" } as any)} />
        <span class="col">
          <span>Stabilize handheld camera shake</span>
          <span class="faint small">Smooths shaky camcorder movement while keeping pans and zooms natural</span>
        </span>
      </label>
      <label class="row toggle-row">
        <input type="checkbox" bind:checked={whiteBalance} {...({ switch: "" } as any)} />
        <span class="col">
          <span>Auto-fix tape color cast (white balance)</span>
          <span class="faint small">Removes green VHS tint with one clip-wide correction (zero color flicker)</span>
        </span>
      </label>
      <label class="row toggle-row">
        <input type="checkbox" bind:checked={anchorFaces} {...({ switch: "" } as any)} />
        <span class="col">
          <span>Also anchor faces from still photos (combined)</span>
          <span class="faint small">Automatically matches &amp; anchors faces from a high-res photo folder right after revamp (~+27% time). To review &amp; edit photo matches first, leave off and run <em>Anchor faces…</em> afterwards.</span>
        </span>
      </label>
      {#if anchorFaces}
        <div class="col stills-box">
          <div class="row stills-row">
            <input type="text" class="grow mono small" placeholder="/path/to/wedding-photos-folder" bind:value={stillsDir} spellcheck="false" />
            <button type="button" class="small" onclick={pickStillsFolder}>Browse…</button>
          </div>
          {#if needsStills}
            <span class="warn small">Choose a folder of high-res still photos to enable combined face anchoring.</span>
          {/if}
        </div>
      {/if}
      <label class="row block-row">
        <span class="col grow">
          <span>Checkpoint block size</span>
          <span class="faint small">Saves completed blocks to disk (5–60 s) so long runs stay low-RAM and can cancel &amp; resume safely</span>
        </span>
        <span class="row block-input">
          <input type="number" min="5" max="60" step="1" bind:value={blockSec} aria-label="Checkpoint block size in seconds" />
          <span class="dim small">s</span>
        </span>
      </label>
    </div>

    <div class="estimate-box" aria-live="polite">
      {#if !validRange}
        <span class="warn">Choose a stretch of at least 1 second within the video length ({formatDuration(maxDur)}).</span>
      {:else if estimate}
        <div class="row est-top">
          <span class="dim">Estimated time</span>
          <span class="est-time">{estimate.est_label}</span>
          {#if estimate.face_est_label}
            <span class="faint small">(incl. {estimate.face_est_label} faces)</span>
          {/if}
          <span class="spacer"></span>
          <span class="mono faint">{estimate.est_frames} frames · ~{estimate.memory_gb} GB RAM</span>
        </div>
        {#if estimate.disk_ok === false}
          <div class="error-box small est-note">
            Not enough free disk space ({estimate.free_disk_gb?.toFixed(1)} GB free, need ~{estimate.est_disk_gb?.toFixed(1)} GB).
          </div>
        {:else if estimate.est_seconds > 1200 && !hasOverlappingSample}
          <div class="warn small est-note">
            Long stretch ({formatDuration(durationSec)} · ~{estimate.est_blocks ?? 1} checkpoints): saved every ~{effBlockSec} s and safe to cancel &amp; resume anytime. You can also test a 10–15 s sample first or use Fast.
          </div>
        {:else if (estimate.est_blocks ?? 1) > 1 || hasOverlappingSample}
          <div class="cp-note small est-note">
            Auto-checkpointed every ~{effBlockSec} s ({estimate.est_blocks ?? 1} {(estimate.est_blocks ?? 1) === 1 ? "block" : "blocks"}) · safe to cancel &amp; resume anytime without losing completed blocks.
          </div>
        {/if}
      {:else if estimating}
        <span class="dim">Calculating time estimate…</span>
      {/if}
    </div>

    {#if error}
      <div class="error-box">{error}</div>
    {/if}

    <footer class="dlg-foot row">
      <span class="faint small">Runs in the background · keeps Mac awake · cancel &amp; resume anytime</span>
      <span class="spacer"></span>
      <button type="button" onclick={() => dialogEl?.close()}>Cancel</button>
      <!-- svelte-ignore a11y_autofocus -->
      <button type="submit" class="primary" autofocus disabled={!validRange || submitting || estimate?.disk_ok === false || needsStills}>
        {submitting ? "Starting…" : `Start revamp${anchorFaces ? " + faces" : ""}${estimate ? ` (${estimate.est_label})` : ""}`}
      </button>
    </footer>
  </form>
  {#if browsingStills}
    <FolderBrowser
      mode="dir"
      start={stillsDir || "~"}
      title="Choose high-res still photos folder"
      onpick={(p) => { stillsDir = p; browsingStills = false; }}
      onclose={() => (browsingStills = false)}
    />
  {/if}
</dialog>

<style>
  dialog {
    padding: 0;
    margin: auto;
    width: min(560px, 94vw);
    max-height: 90vh;
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 5px;
    box-shadow: 0 18px 50px rgb(0 0 0 / 0.65);
  }
  dialog[open] {
    display: flex;
    flex-direction: column;
  }
  dialog:modal {
    overscroll-behavior: contain;
  }
  dialog::backdrop {
    background: rgb(0 0 0 / 0.58);
    overflow: hidden;
    overscroll-behavior: contain;
  }
  .dlg-head {
    flex: 0 0 36px;
    padding: 0 8px 0 14px;
    background: var(--bg-header);
    border-bottom: 1px solid var(--gap);
  }
  h1 { font-size: 13px; font-weight: 600; }
  .dlg-body {
    padding: 14px 16px 16px;
    gap: 12px;
    overflow: auto;
  }
  .source-bar {
    padding: 6px 10px;
    background: var(--bg-sunken);
    border: 1px solid var(--border);
    border-radius: var(--radius);
  }
  .strong { font-weight: 600; }
  .hint { margin: 0; font-size: 11.5px; line-height: 1.45; }
  .range-row { align-items: flex-end; gap: 10px; }
  .round-note { color: var(--accent); margin-top: -6px; }
  .field { gap: 3px; }
  .field input[type="number"] { width: 96px; }
  .grow { flex: 1; min-width: 0; }
  .presets {
    border: none;
    padding: 0;
    margin: 0;
    gap: 6px;
  }
  .presets legend { font-size: 11.5px; margin-bottom: 4px; }
  .preset-card {
    padding: 8px 10px;
    background: var(--bg-raised);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    cursor: pointer;
    align-items: flex-start;
  }
  .preset-card.selected {
    border-color: var(--accent);
    background: color-mix(in srgb, var(--accent) 12%, var(--bg-raised));
  }
  .preset-card input { margin-top: 2px; }
  .toggles { gap: 8px; }
  .toggle-row { align-items: flex-start; cursor: pointer; }
  .toggle-row input { margin-top: 2px; cursor: pointer; }
  .block-row { align-items: center; gap: 10px; padding-top: 2px; }
  .block-input { gap: 4px; align-items: center; flex: none; }
  .block-input input { width: 64px; text-align: right; }
  .stills-box { margin-left: 26px; gap: 4px; }
  .stills-row { gap: 6px; }
  .cp-note { color: var(--ok); }
  .estimate-box {
    padding: 10px 12px;
    background: var(--bg-sunken);
    border: 1px solid var(--border);
    border-radius: var(--radius);
  }
  .est-top { gap: 10px; }
  .est-time {
    font-size: 15px;
    font-weight: 700;
    color: var(--ok);
    font-variant-numeric: tabular-nums;
  }
  .est-note { margin-top: 6px; }
  .small { font-size: 11px; }
  .dlg-foot {
    padding-top: 8px;
    border-top: 1px solid var(--border);
    gap: 8px;
  }
</style>
