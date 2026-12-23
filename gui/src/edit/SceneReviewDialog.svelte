<script lang="ts">
  // Large-screen review & subtitle editor for a Source stretch — watch the Revamped HD / HD+Faces
  // picture with your selected Cleaned voice and live subtitles overlay, and edit/time/translate
  // every subtitle line right underneath (mirroring the Output pane's full-window Review mode).
  import { onDestroy, onMount, untrack } from "svelte";
  import { api, media, type Output, type Source, type VideoRevamp } from "../lib/api";
  import type { Clip } from "../lib/edit";
  import { revampLabel } from "../lib/edit";
  import { queued, reportError, store, toast } from "../lib/state.svelte";
  import { cueAt, timelineCues, type Track } from "../lib/subtitles";
  import { formatClock, formatDuration } from "../lib/time";
  import { versionName } from "../media/pieces";
  import Icon from "../components/Icon.svelte";
  import GenerateSubtitles from "./GenerateSubtitles.svelte";
  import SubtitleFocus from "./SubtitleFocus.svelte";
  import SubtitlesPanel from "./SubtitlesPanel.svelte";
  import { canUndo, edit as editSubs, loadDoc, setTrack, subs, undo } from "./subtitles.svelte";

  const ORIG = "__original";
  const TRACKS: [Track, string][] = [["off", "Off"], ["mixed", "Mixed"], ["en", "English"], ["he", "Hebrew"]];

  let {
    source,
    startSec,
    endSec,
    revamps = [],
    cleanedOutputs = [],
    initialRevampId = null,
    initialCleanedFile = null,
    initialTime = null,
    onexportscene,
    onclose,
  }: {
    source: Source;
    startSec: number;
    endSec: number;
    revamps?: VideoRevamp[];
    cleanedOutputs?: Output[];
    initialRevampId?: string | null;
    initialCleanedFile?: string | null;
    initialTime?: number | null;
    onexportscene?: (chosen: {
      revampId: string | null;
      cleanedFile: string | null;
      subMode: "none" | "burn";
      subLang: "mixed" | "he" | "en" | null;
    }) => void;
    onclose: () => void;
  } = $props();

  let dialogEl = $state<HTMLDialogElement | null>(null);
  let videoEl = $state<HTMLVideoElement | null>(null);
  let audioEl = $state<HTMLAudioElement | null>(null);
  let focusBar = $state<ReturnType<typeof SubtitleFocus> | null>(null);

  const dur = $derived(Math.max(0.1, endSec - startSec));

  let revampId = $state<string>(untrack(() => initialRevampId ?? (revamps[0]?.id ?? ORIG)));
  let cleanedFile = $state<string>(untrack(() => initialCleanedFile ?? (cleanedOutputs[0]?.file ?? ORIG)));
  let soundOn = $state(true);
  let loopOn = $state(false);
  let playing = $state(false);
  let localTime = $state(untrack(() => {
    if (initialTime != null && initialTime >= startSec && initialTime <= endSec) return initialTime - startSec;
    return 0;
  }));
  let viewTab = $state<"focus" | "all">("focus");
  let showGenerate = $state(false);
  let translating = $state<"en" | "he" | null>(null);

  // Ensure subtitle track is visible by default when opening Review if currently "off"
  $effect(() => {
    void loadDoc(source.id);
  });
  onMount(() => {
    if (subs.track === "off") setTrack("mixed");
  });

  const selectedRevamp = $derived(revampId === ORIG ? null : (revamps.find((r) => r.id === revampId) ?? null));
  const selectedCleaned = $derived(cleanedFile === ORIG ? null : (cleanedOutputs.find((o) => o.file === cleanedFile) ?? null));

  const cleanedRange = $derived.by(() => {
    const o = selectedCleaned;
    const w = o?.window;
    if (!o || !w || w.actual_duration_sec == null) return null;
    return {
      url: media.outputAudio(o.file),
      startSec: w.actual_start_sec,
      endSec: w.actual_start_sec + w.actual_duration_sec,
      label: versionName(o),
    };
  });

  const videoSpec = $derived.by(() => {
    const r = selectedRevamp;
    if (r) {
      const rev = r.preview_rev ?? r.completed_blocks ?? 0;
      const base = media.file(r.restored_path);
      return {
        url: rev ? `${base}&v=${rev}` : base,
        offset: Math.max(0, startSec - r.start_sec),
      };
    }
    return {
      url: `/media/proxy?source=${encodeURIComponent(source.id)}`,
      offset: startSec,
    };
  });

  const syntheticClips = $derived<Clip[]>([
    {
      id: "source-review",
      source: source.id,
      in_sec: startSec,
      out_sec: endSec,
      audio: null,
    },
  ]);
  const subTrack = $derived(subs.track);
  const items = $derived(subTrack === "off" ? [] : timelineCues(syntheticClips, subs.docs, subTrack));
  const allCues = $derived(timelineCues(syntheticClips, subs.docs, "mixed"));
  const shownSub = $derived(subTrack === "off" ? null : cueAt(items, localTime));

  const subJob = $derived(
    store.jobs.find(
      (j) =>
        (j.type === "subtitles" || j.type === "subtitles_translate") &&
        (j.state === "running" || j.state === "queued") &&
        j.meta?.source_id === source.id,
    ) ?? null,
  );

  function isInsideCleaned(curLocal: number): boolean {
    const cr = cleanedRange;
    if (!cr) return false;
    const srcT = startSec + curLocal;
    return srcT >= cr.startSec && srcT < cr.endSec - 0.03;
  }

  function syncAudio(curLocal: number, masterPlaying: boolean) {
    const cr = cleanedRange;
    const a = audioEl;
    const inside = !!(cr && a && isInsideCleaned(curLocal));
    const muteVid = !soundOn || inside;
    if (videoEl && videoEl.muted !== muteVid) videoEl.muted = muteVid;
    if (!cr || !a) return;
    const expected = Math.max(0, startSec + curLocal - cr.startSec);
    if (!soundOn || !inside || !masterPlaying) {
      if (!a.paused) a.pause();
      if (inside && !a.seeking && a.readyState >= 1 && Math.abs(a.currentTime - expected) > 0.05) {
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

  let raf = 0;
  function loop() {
    if (videoEl) {
      const rel = videoEl.currentTime - videoSpec.offset;
      if (!videoEl.paused && rel >= dur - 0.03) {
        if (loopOn) {
          seekTo(0);
          void videoEl.play().catch(() => {});
        } else {
          videoEl.pause();
          audioEl?.pause();
          playing = false;
          localTime = dur;
        }
      } else {
        localTime = Math.max(0, Math.min(dur, rel));
      }
      syncAudio(localTime, !videoEl.paused);
    }
    raf = requestAnimationFrame(loop);
  }

  onMount(() => {
    const dlg = dialogEl;
    if (dlg && !dlg.open) dlg.showModal();
    raf = requestAnimationFrame(loop);
  });
  onDestroy(() => {
    cancelAnimationFrame(raf);
    videoEl?.pause();
    audioEl?.pause();
  });

  $effect(() => {
    void soundOn;
    void cleanedRange;
    syncAudio(localTime, !!videoEl && !videoEl.paused);
  });

  let pendingSeek = untrack(() => localTime);
  let resumeAfterSwitch = false;

  function preserveAndSwitch(fn: () => void) {
    resumeAfterSwitch = !!videoEl && !videoEl.paused;
    pendingSeek = Math.max(0, Math.min(dur, localTime));
    videoEl?.pause();
    audioEl?.pause();
    playing = false;
    fn();
  }

  function onVideoLoaded() {
    if (!videoEl) return;
    const t = Math.max(0, Math.min(dur, pendingSeek));
    videoEl.currentTime = videoSpec.offset + t;
    localTime = t;
    videoEl.muted = !soundOn || isInsideCleaned(t);
    const shouldPlay = resumeAfterSwitch;
    resumeAfterSwitch = false;
    if (shouldPlay) {
      void videoEl.play().catch(() => {});
      syncAudio(t, true);
    } else {
      syncAudio(t, false);
    }
  }

  function seekTo(sec: number) {
    const clamped = Math.max(0, Math.min(dur, sec));
    localTime = clamped;
    pendingSeek = clamped;
    if (videoEl && videoEl.readyState >= 1) {
      videoEl.currentTime = videoSpec.offset + clamped;
    }
    if (audioEl && cleanedRange && audioEl.readyState >= 1) {
      const srcT = startSec + clamped;
      if (srcT >= cleanedRange.startSec && srcT < cleanedRange.endSec) {
        audioEl.currentTime = srcT - cleanedRange.startSec;
      }
    }
  }

  function pauseVideo() {
    videoEl?.pause();
    audioEl?.pause();
    playing = false;
  }

  function playVideo() {
    if (!videoEl) return;
    if (localTime >= dur - 0.05) seekTo(0);
    videoEl.muted = !soundOn || isInsideCleaned(localTime);
    void videoEl.play().catch(() => {});
    syncAudio(localTime, true);
  }

  function togglePlay() {
    if (!videoEl) return;
    if (videoEl.paused) playVideo();
    else pauseVideo();
  }

  function playFrom(sec: number) {
    seekTo(sec);
    playVideo();
  }

  async function addLineHere() {
    const s = startSec + localTime;
    const e = Math.min(endSec, s + 2.0);
    if (e - s < 0.3) return toast("Move slightly earlier to add a line", "error");
    await editSubs(source.id, [{ op: "add", start: s, end: e, text: "…" }], "an added line");
  }

  async function translateStretch(to: "en" | "he") {
    translating = to;
    try {
      const job = await api.submit({
        type: "subtitles_translate",
        source_id: source.id,
        to,
        start_sec: startSec,
        duration_sec: dur,
        mode: "missing",
      });
      queued(job);
      toast(`Translating subtitles to ${to === "en" ? "English" : "Hebrew"}…`);
    } catch (e) {
      reportError(e);
    } finally {
      translating = null;
    }
  }

  function onKeydown(ev: KeyboardEvent) {
    const el = ev.target as HTMLElement | null;
    const tag = el?.tagName;
    const isTextInput =
      el?.isContentEditable ||
      tag === "TEXTAREA" ||
      (tag === "INPUT" && !["range", "checkbox", "radio", "button"].includes((el as HTMLInputElement).type));
    if (isTextInput) return;

    const mod = ev.metaKey || ev.ctrlKey;
    const k = ev.key.toLowerCase();
    if (ev.key === " " || ev.code === "Space") {
      ev.preventDefault();
      ev.stopPropagation();
      togglePlay();
    } else if (tag === "SELECT") {
      return;
    } else if (k === "m" && !mod) {
      ev.preventDefault();
      soundOn = !soundOn;
    } else if (ev.key === "ArrowLeft") {
      ev.preventDefault();
      seekTo(localTime - (ev.shiftKey ? 5 : 1));
    } else if (ev.key === "ArrowRight") {
      ev.preventDefault();
      seekTo(localTime + (ev.shiftKey ? 5 : 1));
    } else if (ev.key === "ArrowUp" && !mod) {
      ev.preventDefault();
      const t = focusBar?.neighbour(-1);
      if (t != null) seekTo(t);
    } else if (ev.key === "ArrowDown" && !mod) {
      ev.preventDefault();
      const t = focusBar?.neighbour(1);
      if (t != null) seekTo(t);
    } else if (k === "r" && !mod) {
      ev.preventDefault();
      focusBar?.replay();
    } else if (mod && k === "k") {
      ev.preventDefault();
      focusBar?.looked();
    } else if (mod && k === "z" && !ev.shiftKey && canUndo()) {
      ev.preventDefault();
      void undo();
    }
  }

  function handleClose() {
    pauseVideo();
    if (dialogEl) dialogEl.returnValue = "";
    onclose();
  }
</script>

<svelte:window onkeydown={onKeydown} />

<dialog
  bind:this={dialogEl}
  aria-labelledby="scene-review-title"
  {...({ closedby: "any" } as any)}
  onclose={handleClose}
>
  <header class="dlg-head row">
    <h1 id="scene-review-title">
      Review &amp; Subtitles · {formatClock(startSec)}–{formatClock(endSec)}
    </h1>

    <label class="row picker">
      <span class="dim tiny">Picture</span>
      <select value={revampId} onchange={(e) => { const s = e.target as HTMLSelectElement; preserveAndSwitch(() => (revampId = s.value)); s.blur(); }}>
        <option value={ORIG}>Original video</option>
        {#each revamps as r (r.id)}
          <option value={r.id}>{r.anchored_faces ? "HD+Faces" : "HD"} · {revampLabel(r)}</option>
        {/each}
      </select>
    </label>

    <label class="row picker">
      <span class="dim tiny">Sound</span>
      <select value={cleanedFile} onchange={(e) => { const s = e.target as HTMLSelectElement; cleanedFile = s.value; s.blur(); }}>
        <option value={ORIG}>Original sound</option>
        {#each cleanedOutputs as o (o.file)}
          <option value={o.file}>Cleaned · {versionName(o)}</option>
        {/each}
      </select>
    </label>

    <button type="button" class="small sound-btn" class:muted={!soundOn} onclick={() => (soundOn = !soundOn)} title="Mute / unmute (M)">
      {soundOn ? "🔊" : "🔇"}
    </button>

    <div class="seg row" role="group" aria-label="Subtitles shown on video">
      {#each TRACKS as [t, lbl] (t)}
        <button type="button" class="small" class:on={subTrack === t} aria-pressed={subTrack === t}
                onclick={() => setTrack(t)}>{lbl}</button>
      {/each}
    </div>

    <span class="spacer"></span>

    <button type="button" class="small" class:primary={!allCues.length} onclick={() => (showGenerate = !showGenerate)}>
      {showGenerate ? "Hide generator" : allCues.length ? "Generate…" : "Generate subtitles…"}
    </button>
    {#if allCues.length}
      <button type="button" class="small" disabled={!!translating} onclick={() => translateStretch("en")} title="Translate missing lines to English">→ EN</button>
      <button type="button" class="small" disabled={!!translating} onclick={() => translateStretch("he")} title="Translate missing lines to Hebrew">→ HE</button>
      <button type="button" class="small" class:on={viewTab === "all"} onclick={() => (viewTab = viewTab === "focus" ? "all" : "focus")}
              title="Switch between single-line Focus editor and All lines table">
        {viewTab === "focus" ? `All lines (${allCues.length})` : "Focus editor"}
      </button>
    {:else}
      <button type="button" class="small" onclick={addLineHere} title="Insert a subtitle cue manually at the current playhead">＋ Add line</button>
    {/if}
    {#if onexportscene}
      <button type="button" class="small primary" onclick={() => {
        const chosen = {
          revampId: revampId === ORIG ? null : revampId,
          cleanedFile: cleanedFile === ORIG ? null : cleanedFile,
          subMode: (allCues.length > 0 && subTrack !== "off" ? "burn" : "none") as "none" | "burn",
          subLang: (subTrack === "off" ? null : subTrack) as "mixed" | "he" | "en" | null,
        };
        dialogEl?.close();
        onexportscene(chosen);
      }}>Export scene…</button>
    {/if}
    <button type="button" class="icon ghost" aria-label="Close" title="Close (Esc)" onclick={() => dialogEl?.close()}>
      <Icon name="x" />
    </button>
  </header>

  {#if cleanedRange}
    <audio bind:this={audioEl} src={cleanedRange.url} preload="auto"></audio>
  {/if}

  <div class="dlg-body col">
    {#if showGenerate}
      <div class="card gen-drawer">
        <GenerateSubtitles
          stretches={[{
            source: source.id,
            sourceName: source.name,
            start: startSec,
            end: endSec,
            cleaned: selectedCleaned,
          }]}
          docs={subs.docs}
          again={allCues.length > 0}
          onqueued={() => (showGenerate = false)}
          onclose={() => (showGenerate = false)}
        />
      </div>
    {/if}

    <div class="stage">
      <div class="video-wrap">
        <!-- svelte-ignore a11y_media_has_caption -->
        <video
          bind:this={videoEl}
          src={videoSpec.url}
          preload="auto"
          playsinline
          muted={!soundOn || isInsideCleaned(localTime)}
          onclick={togglePlay}
          onloadedmetadata={onVideoLoaded}
          onplay={() => (playing = true)}
          onpause={() => (playing = false)}
        ></video>
        {#if shownSub}
          <div class="subs-overlay" class:missing={shownSub.missing}>
            {#each shownSub.text.split("\n") as line, k (k)}
              <div dir="auto">{line}</div>
            {/each}
            {#if shownSub.missing}
              <span class="sub-tag">not translated</span>
            {:else if shownSub.stale}
              <span class="sub-tag">out of date</span>
            {/if}
          </div>
        {/if}
        {#if subJob}
          <span class="job-pill">{subJob.title}…</span>
        {/if}
      </div>
    </div>

    <div class="transport row">
      <!-- svelte-ignore a11y_autofocus -->
      <button type="button" class="small" autofocus onclick={togglePlay} title="Play / Pause (Space)">
        {playing ? "❚❚ Pause" : "▶ Play"}
      </button>
      <button type="button" class="small" onclick={() => seekTo(localTime - 1)} title="Back 1 s (←)">−1 s</button>
      <button type="button" class="small" onclick={() => seekTo(localTime + 1)} title="Forward 1 s (→)">+1 s</button>
      {#if allCues.length}
        <button type="button" class="small" onclick={() => { const t = focusBar?.neighbour(-1); if (t != null) seekTo(t); }} title="Previous subtitle line (↑)">↑ Line</button>
        <button type="button" class="small" onclick={() => { const t = focusBar?.neighbour(1); if (t != null) seekTo(t); }} title="Next subtitle line (↓)">↓ Line</button>
        <button type="button" class="small" onclick={() => focusBar?.replay()} title="Replay current line (R)">↻ Again</button>
      {/if}
      <input
        class="scrubber"
        type="range"
        min="0"
        max={dur}
        step="0.04"
        value={localTime}
        aria-label="Scene playhead"
        oninput={(e) => seekTo(Number((e.target as HTMLInputElement).value))}
      />
      <span class="mono small">
        {formatClock(startSec + localTime)} <span class="faint">({localTime.toFixed(1)}s / {formatDuration(dur)})</span>
      </span>
      <label class="row tiny loop-lbl" title="Loop playback inside this scene">
        <input type="checkbox" bind:checked={loopOn} /> Loop
      </label>
    </div>

    <div class="editor-area">
      {#if viewTab === "all" && allCues.length}
        <div class="table-wrap">
          <SubtitlesPanel
            clips={syntheticClips}
            time={localTime}
            selected="source-review"
            sourceName={() => source.name}
            onseek={(t) => seekTo(t)}
            onplay={(from) => playFrom(from)}
          />
        </div>
      {:else}
        <SubtitleFocus
          bind:this={focusBar}
          clips={syntheticClips}
          time={localTime}
          onseek={(t) => seekTo(t)}
          onplay={(from) => playFrom(from)}
          onpause={pauseVideo}
          onresume={playVideo}
        />
      {/if}
    </div>
  </div>
</dialog>

<style>
  dialog {
    padding: 0;
    margin: auto;
    width: min(1440px, 96vw);
    height: min(920px, 95vh);
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    box-shadow: 0 24px 70px rgb(0 0 0 / 0.78);
  }
  dialog[open] {
    display: flex;
    flex-direction: column;
  }
  dialog::backdrop {
    background: rgb(0 0 0 / 0.76);
  }
  .dlg-head {
    flex: 0 0 auto;
    padding: 7px 10px 7px 14px;
    background: var(--bg-header);
    border-bottom: 1px solid var(--gap);
    gap: 8px;
    flex-wrap: wrap;
  }
  h1 { font-size: 13px; font-weight: 600; white-space: nowrap; }
  .picker { gap: 4px; }
  .picker select { max-width: 210px; font-size: 11.5px; padding: 3px 6px; }
  .seg { gap: 0; }
  .seg button { border-radius: 0; margin-left: -1px; }
  .seg button:first-child { border-radius: var(--radius) 0 0 var(--radius); margin-left: 0; }
  .seg button:last-child { border-radius: 0 var(--radius) var(--radius) 0; }
  .seg button.on, button.on { background: var(--accent-dim); border-color: var(--accent); color: #fff; z-index: 1; }
  .sound-btn.muted { color: var(--warn); }

  .dlg-body {
    flex: 1 1 0;
    min-height: 0;
    padding: 8px 12px 10px;
    gap: 8px;
    overflow: hidden;
  }
  .gen-drawer {
    flex: 0 0 auto;
    padding: 8px 12px;
    max-height: 36vh;
    overflow: auto;
  }
  .stage {
    flex: 1 1 0;
    min-height: 200px;
    background: #000;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    position: relative;
  }
  .video-wrap {
    position: relative;
    width: 100%;
    height: 100%;
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
  }
  video {
    max-width: 100%;
    max-height: 100%;
    width: auto;
    height: auto;
    object-fit: contain;
    cursor: pointer;
    display: block;
  }
  .subs-overlay {
    position: absolute;
    left: 50%;
    bottom: 5%;
    transform: translateX(-50%);
    max-width: 86%;
    padding: 6px 16px;
    border-radius: 8px;
    background: rgb(0 0 0 / 0.68);
    color: #fbfbfb;
    font-size: clamp(16px, 2.1vw, 28px);
    font-weight: 500;
    line-height: 1.35;
    text-align: center;
    text-shadow: 0 1px 4px rgb(0 0 0 / 0.9);
    pointer-events: none;
    unicode-bidi: plaintext;
  }
  .subs-overlay.missing {
    opacity: 0.82;
    border: 1px dashed var(--warn);
  }
  .sub-tag {
    display: inline-block;
    margin-top: 2px;
    padding: 0 6px;
    border-radius: 3px;
    font-size: 11px;
    background: rgb(0 0 0 / 0.75);
    color: var(--warn);
  }
  .job-pill {
    position: absolute;
    top: 10px;
    right: 10px;
    padding: 3px 8px;
    border-radius: 4px;
    background: rgb(0 0 0 / 0.72);
    color: #9dc5ff;
    font-size: 11px;
  }
  .transport {
    flex: 0 0 auto;
    gap: 6px;
    flex-wrap: wrap;
    align-items: center;
  }
  .scrubber { flex: 1; min-width: 140px; padding: 0; border: none; background: transparent; accent-color: var(--accent); }
  .loop-lbl { gap: 4px; cursor: pointer; }
  .editor-area {
    flex: 0 0 auto;
    max-height: 36vh;
    overflow: auto;
  }
  .table-wrap {
    height: 32vh;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    border: 1px solid var(--border);
    border-radius: var(--radius);
  }
  .small { font-size: 11.5px; }
  .tiny { font-size: 10.5px; }
</style>
