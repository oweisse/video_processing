<script lang="ts">
  // Multi-version side-by-side comparison modal: compare Original vs any Revamped HD version,
  // OR compare two different Revamped HD versions side-by-side, with and without sound, and
  // choose which version goes into the output pane.
  import { onDestroy, onMount, untrack } from "svelte";
  import { media, type VideoRevamp } from "../lib/api";
  import { revampLabel } from "../lib/edit";
  import { store } from "../lib/state.svelte";
  import { formatClock, formatDuration } from "../lib/time";
  import Icon from "../components/Icon.svelte";

  type ViewMode = "side_by_side" | "left" | "right";
  const ORIG = "__original";

  export interface CompareCleanedAudio {
    label: string;
    url: string;
    startSec: number;
    endSec: number;
  }

  let {
    versions,
    initialRight,
    initialLeft = null,
    sourceId,
    cleanedAudio = null,
    activeRevampId = undefined,
    modeLabel = "clip",
    previewOnly = false,
    liveJobId = null,
    onrefresh,
    onclose,
    onuse,
    onanchor,
    onresume,
  }: {
    versions: VideoRevamp[];
    initialRight: VideoRevamp;
    initialLeft?: VideoRevamp | null;
    sourceId: string;
    /** Optional selected cleaned voice track; plays in sync instead of original audio when enabled. */
    cleanedAudio?: CompareCleanedAudio | null;
    /** When inspecting an output clip: revamp.id if using a revamp, null if using original; undefined from Source. */
    activeRevampId?: string | null;
    modeLabel?: "clip" | "stretch";
    /** Read-only live preview of an actively running checkpointed revamp. */
    previewOnly?: boolean;
    liveJobId?: string | null;
    onrefresh?: () => Promise<VideoRevamp | null>;
    onclose: () => void;
    onuse?: (chosen: VideoRevamp | null) => void;
    onanchor?: (r: VideoRevamp) => void;
    onresume?: (r: VideoRevamp) => void;
  } = $props();

  let dialogEl = $state<HTMLDialogElement | null>(null);
  let singleEl = $state<HTMLVideoElement | null>(null);
  let leftEl = $state<HTMLVideoElement | null>(null);
  let rightEl = $state<HTMLVideoElement | null>(null);
  let cleanAudioEl = $state<HTMLAudioElement | null>(null);

  // Deduplicate versions while ensuring initialRight is always included.
  const allVersions = $derived.by(() => {
    const map = new Map<string, VideoRevamp>();
    for (const v of versions) map.set(v.id, v);
    map.set(initialRight.id, initialRight);
    return [...map.values()].sort((a, b) => (b.created ?? "").localeCompare(a.created ?? ""));
  });

  let leftId = $state<string>(untrack(() => initialLeft?.id ?? ORIG));
  let rightId = $state<string>(untrack(() => initialRight.id));
  let view = $state<ViewMode>("side_by_side");
  let soundOn = $state(true);
  let useCleanedAudio = $state(untrack(() => !!cleanedAudio));
  let playing = $state(false);
  let localTime = $state(0);

  const leftRevamp = $derived(leftId === ORIG ? null : (allVersions.find((v) => v.id === leftId) ?? null));
  const rightRevamp = $derived(rightId === ORIG ? null : (allVersions.find((v) => v.id === rightId) ?? null));

  const optionLabel = (r: VideoRevamp) => {
    const when = r.created ? ` · ${r.created.slice(11, 16)}` : "";
    const prefix = r.anchored_faces ? "HD+Faces" : "HD";
    return `${prefix} · ${revampLabel(r)} (${r.width}×${r.height}${when})`;
  };
  const shortTitle = (r: VideoRevamp | null) => (r ? `${r.anchored_faces ? "HD+Faces" : "HD"} · ${revampLabel(r)}` : "Original video");

  const anchorTarget = $derived.by(() => {
    if (rightRevamp && !rightRevamp.anchored_faces && rightRevamp.status !== "partial") return rightRevamp;
    if (leftRevamp && !leftRevamp.anchored_faces && leftRevamp.status !== "partial") return leftRevamp;
    return null;
  });

  // Compute common source time window [winStart, winEnd] across the two chosen sides.
  const windowRange = $derived.by(() => {
    if (leftRevamp && rightRevamp) {
      const a = Math.max(leftRevamp.start_sec, rightRevamp.start_sec);
      const b = Math.min(leftRevamp.end_sec, rightRevamp.end_sec);
      if (b > a + 0.1) return { start: a, end: b, disjoint: false };
      return { start: rightRevamp.start_sec, end: rightRevamp.end_sec, disjoint: true };
    }
    const r = rightRevamp ?? leftRevamp ?? initialRight;
    return { start: r.start_sec, end: r.end_sec, disjoint: false };
  });
  const duration = $derived(Math.max(0.1, windowRange.end - windowRange.start));

  // Use the pre-rendered frame-locked before_after.mp4 whenever comparing Original (Left) vs a Revamp (Right)
  // in side-by-side mode; for any other pair (e.g. Revamp A vs Revamp B), sync two <video> players side-by-side.
  const useSinglePrebuilt = $derived(
    view === "side_by_side" && leftId === ORIG && !!rightRevamp?.has_before_after,
  );
  const useDualSync = $derived(view === "side_by_side" && !useSinglePrebuilt);

  let refreshing = $state(false);
  const liveJob = $derived(liveJobId ? store.jobs.find((j) => j.id === liveJobId) ?? null : null);
  const liveHasNewer = $derived.by(() => {
    if (!liveJob || !rightRevamp) return false;
    const shownRev = rightRevamp.preview_rev ?? rightRevamp.completed_blocks ?? 0;
    const jobRev = liveJob.checkpoint?.preview_rev ?? liveJob.checkpoint?.completed_blocks ?? 0;
    if (jobRev > shownRev) return true;
    return rightRevamp.status === "in_progress" && liveJob.state === "done";
  });

  async function doRefresh() {
    if (!onrefresh || refreshing) return;
    refreshing = true;
    try {
      const keepPlay = playing;
      const keepTime = localTime;
      singleEl?.pause();
      leftEl?.pause();
      rightEl?.pause();
      playing = false;
      const updated = await onrefresh();
      if (updated) {
        pendingSeek = keepTime;
        resumeAfterChange = keepPlay;
      }
    } finally {
      refreshing = false;
    }
  }

  function mediaFor(r: VideoRevamp | null) {
    if (r) {
      const rev = r.preview_rev ?? r.completed_blocks ?? 0;
      const base = media.file(r.restored_path);
      return {
        url: rev ? `${base}&v=${rev}` : base,
        offset: Math.max(0, windowRange.start - r.start_sec),
      };
    }
    return {
      url: `/media/proxy?source=${encodeURIComponent(sourceId)}`,
      offset: windowRange.start,
    };
  }

  const singleSpec = $derived.by(() => {
    if (useSinglePrebuilt && rightRevamp) {
      const base = media.file(rightRevamp.before_after_path);
      const rev = rightRevamp.before_after_mtime || rightRevamp.preview_rev || 0;
      return { url: rev ? `${base}&v=${rev}` : base, offset: 0 };
    }
    return mediaFor(view === "left" ? leftRevamp : rightRevamp);
  });
  const leftSpec = $derived(mediaFor(leftRevamp));
  const rightSpec = $derived(mediaFor(rightRevamp));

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

  // Drift-lock rightVideo to leftVideo (in dual mode) and cleaned voice audio (in both single and dual mode).
  let raf = 0;
  function syncCleanedAudio(curLocal: number, masterPlaying: boolean) {
    const ca = cleanedAudio;
    const a = cleanAudioEl;
    const curSrc = windowRange.start + curLocal;
    const insideClean = !!(ca && a && useCleanedAudio && curSrc >= ca.startSec && curSrc < ca.endSec - 0.03);
    const muteVideo = !soundOn || insideClean;
    if (singleEl && singleEl.muted !== muteVideo) singleEl.muted = muteVideo;
    if (leftEl && leftEl.muted !== muteVideo) leftEl.muted = muteVideo;
    if (rightEl && !rightEl.muted) rightEl.muted = true;
    if (!ca || !a) return;
    const expected = Math.max(0, curSrc - ca.startSec);
    if (!soundOn || !insideClean || !masterPlaying) {
      if (!a.paused) a.pause();
      if (insideClean && !a.seeking && a.readyState >= 1 && Math.abs(a.currentTime - expected) > 0.05) {
        a.currentTime = expected;
      }
      return;
    }
    if (a.paused) {
      if (a.readyState >= 1) {
        a.currentTime = expected;
        void a.play().catch(() => {});
      }
      return;
    }
    if (a.seeking || a.readyState < 2) return;
    const drift = a.currentTime - expected;
    if (Math.abs(drift) > 0.25) a.currentTime = expected;
    const rate = Math.abs(drift) < 0.06 ? 1 : Math.max(0.97, Math.min(1.03, 1 - drift / 2));
    if (a.playbackRate !== rate) a.playbackRate = rate;
  }

  function syncLoop() {
    if (useDualSync && leftEl && rightEl) {
      const lRel = leftEl.currentTime - leftSpec.offset;
      if (playing && lRel >= duration - 0.03) {
        leftEl.pause();
        rightEl.pause();
        cleanAudioEl?.pause();
        playing = false;
        localTime = duration;
      } else {
        localTime = Math.max(0, Math.min(duration, lRel));
        const expectedR = rightSpec.offset + localTime;
        const drift = rightEl.currentTime - expectedR;
        if (!rightEl.seeking && rightEl.readyState >= 2) {
          if (Math.abs(drift) > 0.25) rightEl.currentTime = expectedR;
          else if (playing && Math.abs(drift) > 0.04) rightEl.playbackRate = Math.max(0.92, Math.min(1.08, 1 - drift));
          else if (rightEl.playbackRate !== 1) rightEl.playbackRate = 1;
        }
        if (playing && rightEl.paused && rightEl.readyState >= 2) void rightEl.play().catch(() => {});
        if (!playing && !rightEl.paused) rightEl.pause();
      }
      syncCleanedAudio(localTime, playing && !leftEl.paused);
    } else if (singleEl) {
      const sRel = Math.max(0, Math.min(duration, singleEl.currentTime - singleSpec.offset));
      syncCleanedAudio(sRel, !singleEl.paused);
    }
    raf = requestAnimationFrame(syncLoop);
  }
  onMount(() => { raf = requestAnimationFrame(syncLoop); });
  onDestroy(() => {
    cancelAnimationFrame(raf);
    cleanAudioEl?.pause();
  });

  // Keep mute states updated cleanly (in dual mode only Left outputs sound so audio never doubles).
  $effect(() => {
    void soundOn;
    void useCleanedAudio;
    void cleanedAudio;
    const masterPlaying = useDualSync ? (playing && !!leftEl && !leftEl.paused) : (!!singleEl && !singleEl.paused);
    syncCleanedAudio(localTime, masterPlaying);
  });

  let pendingSeek = 0;
  let resumeAfterChange = false;
  function preserveAndSwitch(fn: () => void) {
    resumeAfterChange = playing;
    pendingSeek = Math.min(localTime, duration);
    singleEl?.pause();
    leftEl?.pause();
    rightEl?.pause();
    cleanAudioEl?.pause();
    playing = false;
    fn();
  }

  function applyPending(el: HTMLVideoElement | null, offset: number, startPlay: boolean) {
    if (!el) return;
    const t = Math.max(0, Math.min(duration, pendingSeek));
    el.currentTime = offset + t;
    localTime = t;
    if (startPlay) {
      void el.play().catch(() => {});
    }
  }

  function isInsideCleaned(curLocal: number): boolean {
    const ca = cleanedAudio;
    if (!ca || !useCleanedAudio) return false;
    const curSrc = windowRange.start + curLocal;
    return curSrc >= ca.startSec && curSrc < ca.endSec - 0.03;
  }

  function onSingleLoaded() {
    if (!singleEl) return;
    singleEl.muted = !soundOn || isInsideCleaned(pendingSeek);
    const shouldPlay = resumeAfterChange;
    resumeAfterChange = false;
    applyPending(singleEl, singleSpec.offset, shouldPlay);
    syncCleanedAudio(localTime, shouldPlay);
  }

  function onDualLoaded() {
    if (!leftEl || !rightEl) return;
    leftEl.muted = !soundOn || isInsideCleaned(pendingSeek);
    rightEl.muted = true;
    const shouldPlay = resumeAfterChange;
    if (leftEl.readyState >= 1) leftEl.currentTime = leftSpec.offset + Math.max(0, Math.min(duration, pendingSeek));
    if (rightEl.readyState >= 1) rightEl.currentTime = rightSpec.offset + Math.max(0, Math.min(duration, pendingSeek));
    if (shouldPlay && leftEl.readyState >= 2 && rightEl.readyState >= 2) {
      resumeAfterChange = false;
      playing = true;
      void leftEl.play().catch(() => {});
      void rightEl.play().catch(() => {});
      syncCleanedAudio(localTime, true);
    }
  }

  function onSingleTimeUpdate() {
    if (!singleEl) return;
    const rel = singleEl.currentTime - singleSpec.offset;
    if (!useSinglePrebuilt && rel >= duration - 0.03) {
      singleEl.pause();
      playing = false;
      localTime = duration;
      return;
    }
    localTime = Math.max(0, Math.min(duration, rel));
  }

  function togglePlay() {
    if (useDualSync) {
      if (!leftEl || !rightEl) return;
      if (playing) {
        leftEl.pause();
        rightEl.pause();
        cleanAudioEl?.pause();
        playing = false;
      } else {
        if (localTime >= duration - 0.05) seekTo(0);
        playing = true;
        leftEl.muted = !soundOn || isInsideCleaned(localTime);
        void leftEl.play().catch(() => {});
        void rightEl.play().catch(() => {});
        syncCleanedAudio(localTime, true);
      }
      return;
    }
    if (!singleEl) return;
    if (singleEl.paused) {
      if (localTime >= duration - 0.05) seekTo(0);
      singleEl.muted = !soundOn || isInsideCleaned(localTime);
      void singleEl.play().catch(() => {});
      syncCleanedAudio(localTime, true);
    } else {
      singleEl.pause();
      cleanAudioEl?.pause();
    }
  }

  function seekTo(sec: number) {
    const clamped = Math.max(0, Math.min(duration, sec));
    localTime = clamped;
    pendingSeek = clamped;
    if (useDualSync) {
      if (leftEl) leftEl.currentTime = leftSpec.offset + clamped;
      if (rightEl) rightEl.currentTime = rightSpec.offset + clamped;
    } else if (singleEl) {
      singleEl.currentTime = singleSpec.offset + clamped;
    }
    if (cleanAudioEl && cleanedAudio && cleanAudioEl.readyState >= 1) {
      const curSrc = windowRange.start + clamped;
      if (curSrc >= cleanedAudio.startSec && curSrc < cleanedAudio.endSec) {
        cleanAudioEl.currentTime = curSrc - cleanedAudio.startSec;
      }
    }
  }

  function swapSides() {
    preserveAndSwitch(() => {
      const prev = leftId;
      leftId = rightId;
      rightId = prev;
    });
  }

  function onKeydown(ev: KeyboardEvent) {
    const el = ev.target as HTMLElement | null;
    const tag = el?.tagName;
    const isTextInput =
      el?.isContentEditable ||
      tag === "TEXTAREA" ||
      (tag === "INPUT" && !["range", "checkbox", "radio", "button"].includes((el as HTMLInputElement).type));
    if (isTextInput) return;

    if (ev.key === " " || ev.code === "Space") {
      // Always play/pause on Space even if a button, select, or range slider has focus
      ev.preventDefault();
      ev.stopPropagation();
      togglePlay();
    } else if (tag === "SELECT") {
      return;
    } else if (ev.key.toLowerCase() === "m") {
      ev.preventDefault();
      soundOn = !soundOn;
    } else if (ev.key === "ArrowLeft") {
      ev.preventDefault();
      seekTo(localTime - (ev.shiftKey ? 5 : 1));
    } else if (ev.key === "ArrowRight") {
      ev.preventDefault();
      seekTo(localTime + (ev.shiftKey ? 5 : 1));
    }
  }

  function gradeTone(grade?: string): string {
    if (!grade) return "mid";
    if (grade.startsWith("A")) return "high";
    if (grade.startsWith("B")) return "good";
    return "mid";
  }

  function formatGain(g?: number): string {
    if (g == null) return "";
    const pts = Math.round(g * 100);
    return pts >= 0 ? `+${pts}%` : `${pts}%`;
  }

  function handleClose() {
    singleEl?.pause();
    leftEl?.pause();
    rightEl?.pause();
    cleanAudioEl?.pause();
    if (dialogEl) dialogEl.returnValue = "";
    onclose();
  }

  const verb = $derived(modeLabel === "clip" ? "Use" : "Add");
</script>

<svelte:window onkeydown={onKeydown} />

<dialog
  bind:this={dialogEl}
  aria-labelledby="compare-dialog-title"
  {...({ closedby: "any" } as any)}
  onclose={handleClose}
>
  <header class="dlg-head row">
    <h1 id="compare-dialog-title">
      Compare Video · {formatClock(windowRange.start)}–{formatClock(windowRange.end)}
    </h1>
    {#if allVersions.length > 1}
      <span class="chip">{allVersions.length} revamped versions</span>
    {/if}
    <span class="spacer"></span>
    {#if activeRevampId !== undefined}
      <span class="chip" class:done={!!activeRevampId}>
        Output: {activeRevampId ? shortTitle(allVersions.find((v) => v.id === activeRevampId) ?? null) : "Original"}
      </span>
    {/if}
    <button type="button" class="icon ghost" aria-label="Close" title="Close (Esc)" onclick={() => dialogEl?.close()}>
      <Icon name="x" />
    </button>
  </header>

  <div class="dlg-body col">
    <div class="toolbar row">
      <label class="row picker">
        <span class="dim small">Left</span>
        <select value={leftId} onchange={(e) => { const sel = e.target as HTMLSelectElement; preserveAndSwitch(() => (leftId = sel.value)); sel.blur(); }}>
          <option value={ORIG}>Original video</option>
          {#each allVersions as v (v.id)}
            <option value={v.id}>{optionLabel(v)}</option>
          {/each}
        </select>
      </label>

      <button type="button" class="small" onclick={swapSides} title="Swap Left and Right">⇄</button>

      <label class="row picker">
        <span class="dim small">Right</span>
        <select value={rightId} onchange={(e) => { const sel = e.target as HTMLSelectElement; preserveAndSwitch(() => (rightId = sel.value)); sel.blur(); }}>
          <option value={ORIG}>Original video</option>
          {#each allVersions as v (v.id)}
            <option value={v.id}>{optionLabel(v)}</option>
          {/each}
        </select>
      </label>

      <div class="seg row" role="group" aria-label="Comparison view mode">
        <button type="button" class:on={view === "side_by_side"} aria-pressed={view === "side_by_side"}
                onclick={() => preserveAndSwitch(() => (view = "side_by_side"))}>Side-by-side</button>
        <button type="button" class:on={view === "left"} aria-pressed={view === "left"}
                onclick={() => preserveAndSwitch(() => (view = "left"))}>Left only</button>
        <button type="button" class:on={view === "right"} aria-pressed={view === "right"}
                onclick={() => preserveAndSwitch(() => (view = "right"))}>Right only</button>
      </div>

      {#if cleanedAudio}
        <div class="seg row" role="group" aria-label="Soundtrack source">
          <button type="button" class:on={useCleanedAudio} aria-pressed={useCleanedAudio}
                  onclick={() => { useCleanedAudio = true; soundOn = true; }}
                  title="Hear the selected cleaned voice ({cleanedAudio.label})">
            Cleaned · {cleanedAudio.label}
          </button>
          <button type="button" class:on={!useCleanedAudio} aria-pressed={!useCleanedAudio}
                  onclick={() => { useCleanedAudio = false; soundOn = true; }}
                  title="Hear the original uncleaned video sound">
            Original sound
          </button>
        </div>
      {/if}

      <button type="button" class="sound-btn" class:muted={!soundOn} aria-pressed={soundOn}
              onclick={() => (soundOn = !soundOn)} title="Toggle sound (M)">
        {soundOn ? "🔊 Sound: On" : "🔇 Sound: Muted"}
      </button>
    </div>

    {#if cleanedAudio}
      <audio bind:this={cleanAudioEl} src={cleanedAudio.url} preload="auto"></audio>
    {/if}

    {#if previewOnly || rightRevamp?.status === "in_progress"}
      {@const liveR = rightRevamp ?? initialRight}
      {@const doneS = Math.round(liveR.duration_sec)}
      {@const reqS = Math.round(liveR.requested_duration_sec ?? liveR.duration_sec)}
      {@const livePct = liveJob?.progress?.total_sec ? Math.min(99, Math.round((100 * liveJob.progress.processed_sec) / liveJob.progress.total_sec)) : null}
      {@const liveEta = liveJob?.progress?.eta_sec != null && liveJob.progress.eta_sec > 1 ? formatDuration(liveJob.progress.eta_sec) : null}
      <div class="live-bar row">
        <span class="chip running">{liveJob?.state === "done" ? "complete" : "live preview"}</span>
        <span class="small">
          {#if liveJob?.state === "done" && liveR.status === "in_progress"}
            Revamp finished! Click Refresh to load the full {reqS} s output.
          {:else}
            Showing <strong>{doneS} of {reqS} s</strong>
            {#if liveR.completed_blocks && liveR.total_blocks} (block {liveR.completed_blocks}/{liveR.total_blocks}){/if}
            {#if liveJob?.state === "running" && livePct !== null} · overall <strong>{livePct}%</strong>{liveEta ? ` (ETA ${liveEta})` : ""}{/if}
            {#if liveHasNewer && liveJob?.checkpoint} · <strong class="ok">block {liveJob.checkpoint.completed_blocks}/{liveJob.checkpoint.total_blocks} ({Math.round(liveJob.checkpoint.completed_sec)} s) ready!</strong>{/if}
          {/if}
        </span>
        <span class="spacer"></span>
        {#if onrefresh}
          <button type="button" class="small" class:primary={liveHasNewer} disabled={refreshing} onclick={doRefresh}>
            {refreshing ? "Refreshing…" : liveHasNewer ? "↻ Load new blocks" : "↻ Refresh"}
          </button>
        {/if}
      </div>
    {/if}

    {#if windowRange.disjoint}
      <div class="warn small">These two revamped versions do not overlap in time — choose two versions that cover the same stretch to compare side-by-side.</div>
    {/if}

    <div class="stage" class:dual={useDualSync}>
      {#if useDualSync}
        <div class="pane">
          <span class="pane-tag">LEFT · {shortTitle(leftRevamp)}</span>
          <!-- svelte-ignore a11y_media_has_caption -->
          <video
            bind:this={leftEl}
            src={leftSpec.url}
            preload="auto"
            playsinline
            muted={!soundOn || isInsideCleaned(localTime)}
            onclick={togglePlay}
            onloadedmetadata={onDualLoaded}
            onplay={() => (playing = true)}
            onpause={() => (playing = false)}
          ></video>
        </div>
        <div class="pane">
          <span class="pane-tag right">RIGHT · {shortTitle(rightRevamp)}</span>
          <!-- svelte-ignore a11y_media_has_caption -->
          <video
            bind:this={rightEl}
            src={rightSpec.url}
            preload="auto"
            playsinline
            muted
            onclick={togglePlay}
            onloadedmetadata={onDualLoaded}
          ></video>
        </div>
      {:else}
        <div class="pane single">
          {#if view !== "side_by_side"}
            <span class="pane-tag">{view === "left" ? `LEFT · ${shortTitle(leftRevamp)}` : `RIGHT · ${shortTitle(rightRevamp)}`}</span>
          {/if}
          <!-- svelte-ignore a11y_media_has_caption -->
          <video
            bind:this={singleEl}
            src={singleSpec.url}
            preload="auto"
            playsinline
            muted={!soundOn || isInsideCleaned(localTime)}
            onclick={togglePlay}
            onloadedmetadata={onSingleLoaded}
            ontimeupdate={onSingleTimeUpdate}
            onplay={() => (playing = true)}
            onpause={() => (playing = false)}
            onended={() => (playing = false)}
          ></video>
        </div>
      {/if}
    </div>

    <div class="transport row">
      <!-- svelte-ignore a11y_autofocus -->
      <button type="button" class="small" autofocus onclick={togglePlay} title="Play / Pause (Space)">
        {playing ? "❚❚ Pause" : "▶ Play"}
      </button>
      <button type="button" class="small" onclick={() => seekTo(localTime - 1)} title="Back 1 s (←)">−1 s</button>
      <button type="button" class="small" onclick={() => seekTo(localTime + 1)} title="Forward 1 s (→)">+1 s</button>
      <input
        class="scrubber"
        type="range"
        min="0"
        max={duration}
        step="0.04"
        value={localTime}
        aria-label="Comparison playhead"
        oninput={(e) => seekTo(Number((e.target as HTMLInputElement).value))}
      />
      <span class="mono small">
        {formatClock(windowRange.start + localTime)} <span class="faint">({localTime.toFixed(1)}s / {duration.toFixed(1)}s)</span>
      </span>
    </div>

    {#if rightRevamp?.attribution?.length || leftRevamp?.attribution?.length}
      {@const attrSides = [
        ...(leftRevamp?.attribution?.length ? [{ label: rightRevamp?.attribution?.length && rightRevamp.id !== leftRevamp.id ? "Left faces" : "Face anchoring report", rev: leftRevamp }] : []),
        ...(rightRevamp?.attribution?.length && rightRevamp.id !== leftRevamp?.id ? [{ label: leftRevamp?.attribution?.length ? "Right faces" : "Face anchoring report", rev: rightRevamp }] : []),
      ]}
      <div class="attr-bar col">
        {#each attrSides as side (side.rev.id)}
          <div class="attr-side col">
            <div class="row attr-head">
              <strong class="dim small">{side.label}</strong>
              <span class="faint tiny">Likeness = match to still photos (0–100) · Gain = identity improvement over base · Δ = visual change · Applied = % of frames passing safety gate</span>
            </div>
            <div class="grade-grid">
              {#each side.rev.attribution ?? [] as a (a.person_id + a.display_name)}
                <div class="grade-pill" title={a.summary}>
                  {#if a.grade}
                    <span class="grade-badge {gradeTone(a.grade)}">{a.grade}</span>
                  {/if}
                  <span class="g-name">{a.display_name}</span>
                  {#if a.mean_likeness != null}
                    <span class="g-stat mono" title="Calibrated match to still photos (0–100)">L {Math.round(a.mean_likeness)}</span>
                  {/if}
                  {#if a.mean_delta_gain != null}
                    <span class="g-stat mono" class:gain-pos={a.mean_delta_gain >= 0.12} title="Identity similarity gain toward reference photos vs un-anchored base">
                      {formatGain(a.mean_delta_gain)}
                    </span>
                  {/if}
                  {#if a.change_pct != null}
                    <span class="g-stat faint mono" title="Visual change from base video">Δ{Math.round(a.change_pct)}%</span>
                  {/if}
                  {#if a.coverage_pct != null}
                    <span class="g-stat faint mono" title="{a.accepted_frames}/{a.total_frames} face frames applied">{Math.round(a.coverage_pct)}%</span>
                  {/if}
                  <span class="g-photos faint tiny">{a.photo_count}p</span>
                </div>
              {/each}
            </div>
          </div>
        {/each}
      </div>
    {/if}

    <footer class="dlg-foot row">
      <span class="faint small"><kbd>Space</kbd> play/pause · <kbd>M</kbd> sound on/off · <kbd>←</kbd>/<kbd>→</kbd> ±1 s</span>
      <span class="spacer"></span>
      {#if previewOnly || rightRevamp?.status === "in_progress"}
        <span class="faint small">Running in the background — close anytime without interrupting the revamp.</span>
        <button type="button" class="primary" onclick={() => dialogEl?.close()}>Close</button>
      {:else}
        {#if onanchor && anchorTarget}
          <button type="button" onclick={() => { const t = anchorTarget; dialogEl?.close(); onanchor(t); }}
                  title="Run still-photo-anchored face restoration on this revamped HD video (lets you verify photo matches first)">
            Anchor faces from photos…
          </button>
        {/if}
        {#if onresume && (rightRevamp?.resumable || leftRevamp?.resumable)}
          {@const resumableTarget = rightRevamp?.resumable ? rightRevamp : leftRevamp!}
          <button type="button" onclick={() => { onresume(resumableTarget); dialogEl?.close(); }}>
            Resume partial ({Math.round(resumableTarget.duration_sec)}/{Math.round(resumableTarget.requested_duration_sec ?? resumableTarget.duration_sec)} s)…
          </button>
        {/if}
        {#if onuse}
          <button type="button" onclick={() => { onuse(null); dialogEl?.close(); }}>
            {verb} Original
          </button>
          {#if leftRevamp && leftRevamp.id !== rightRevamp?.id}
            <button type="button" class="primary" onclick={() => { onuse(leftRevamp); dialogEl?.close(); }}>
              {verb} Left ({revampLabel(leftRevamp)})
            </button>
          {/if}
          {#if rightRevamp}
            <button type="button" class="primary" onclick={() => { onuse(rightRevamp); dialogEl?.close(); }}>
              {verb} {leftRevamp && leftRevamp.id !== rightRevamp.id ? `Right (${revampLabel(rightRevamp)})` : `Revamped HD (${revampLabel(rightRevamp)})`}
            </button>
          {/if}
        {/if}
      {/if}
    </footer>
  </div>
</dialog>

<style>
  dialog {
    padding: 0;
    margin: auto;
    width: min(1280px, 96vw);
    max-height: 94vh;
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 5px;
    box-shadow: 0 20px 60px rgb(0 0 0 / 0.72);
  }
  dialog[open] {
    display: flex;
    flex-direction: column;
  }
  dialog:modal {
    overscroll-behavior: contain;
  }
  dialog::backdrop {
    background: rgb(0 0 0 / 0.68);
    overflow: hidden;
    overscroll-behavior: contain;
  }
  .dlg-head {
    flex: 0 0 38px;
    padding: 0 8px 0 14px;
    background: var(--bg-header);
    border-bottom: 1px solid var(--gap);
    gap: 10px;
  }
  h1 { font-size: 13px; font-weight: 600; }
  .dlg-body {
    padding: 10px 14px 12px;
    gap: 8px;
    min-height: 0;
    flex: 1;
    overflow: auto;
  }
  .toolbar { gap: 8px; flex-wrap: wrap; flex-shrink: 0; }
  .live-bar {
    gap: 8px;
    padding: 6px 10px;
    background: color-mix(in srgb, #9b72f2 12%, var(--bg-raised));
    border: 1px solid color-mix(in srgb, #9b72f2 45%, var(--border));
    border-radius: var(--radius);
    flex-shrink: 0;
  }
  .picker { gap: 5px; }
  .picker select { max-width: 260px; font-size: 11.5px; padding: 3px 6px; }
  .seg { gap: 0; }
  .seg button { border-radius: 0; margin-left: -1px; }
  .seg button:first-child { border-radius: var(--radius) 0 0 var(--radius); margin-left: 0; }
  .seg button:last-child { border-radius: 0 var(--radius) var(--radius) 0; }
  .seg button.on { background: var(--accent-dim); border-color: var(--accent); color: #fff; z-index: 1; }
  .sound-btn.muted { color: var(--warn); }
  .stage {
    background: #000;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    display: flex;
    align-items: center;
    justify-content: center;
    flex: 1 1 auto;
    min-height: 220px;
    max-height: 52vh;
    overflow: hidden;
  }
  .stage.dual {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 2px;
    background: #1a1a1f;
  }
  .pane {
    position: relative;
    width: 100%;
    height: 100%;
    min-height: 0;
    max-height: 52vh;
    display: flex;
    align-items: center;
    justify-content: center;
    background: #000;
    overflow: hidden;
  }
  .pane-tag {
    position: absolute;
    left: 10px;
    top: 10px;
    z-index: 2;
    padding: 2px 8px;
    border-radius: 3px;
    background: rgb(0 0 0 / 0.72);
    color: #fff;
    font-size: 11px;
    font-weight: 600;
    pointer-events: none;
  }
  .pane-tag.right { color: #b99cff; }
  video {
    max-width: 100%;
    max-height: 100%;
    width: auto;
    height: auto;
    object-fit: contain;
    cursor: pointer;
    display: block;
  }
  .transport { gap: 8px; flex-shrink: 0; }
  .scrubber { flex: 1; padding: 0; border: none; background: transparent; accent-color: var(--accent); }
  .attr-bar {
    gap: 5px;
    padding: 6px 10px;
    background: var(--bg-raised);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    flex-shrink: 0;
  }
  .attr-side { gap: 5px; }
  .attr-head { gap: 8px; flex-wrap: wrap; align-items: baseline; }
  .grade-grid { display: flex; flex-wrap: wrap; gap: 6px; }
  .grade-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 3px 8px 3px 4px;
    border-radius: 4px;
    background: var(--bg-sunken);
    border: 1px solid var(--border);
    font-size: 11px;
  }
  .grade-badge {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-width: 22px;
    padding: 1px 4px;
    border-radius: 3px;
    font-weight: 700;
    font-size: 10.5px;
  }
  .grade-badge.high { background: rgb(46 184 114 / 0.22); color: #52e39a; border: 1px solid rgb(46 184 114 / 0.5); }
  .grade-badge.good { background: rgb(74 163 245 / 0.2); color: #7ac0ff; border: 1px solid rgb(74 163 245 / 0.45); }
  .grade-badge.mid { background: rgb(235 178 66 / 0.2); color: #f5c842; border: 1px solid rgb(235 178 66 / 0.45); }
  .g-name { font-weight: 600; color: var(--text); }
  .g-stat { font-size: 10.5px; color: var(--text-dim); }
  .g-stat.gain-pos { color: #52e39a; }
  .g-photos { font-size: 10px; }
  .tiny { font-size: 10px; }
  .small { font-size: 11px; }
  .dlg-foot {
    padding-top: 10px;
    border-top: 1px solid var(--border);
    gap: 8px;
    flex-wrap: wrap;
  }
</style>
