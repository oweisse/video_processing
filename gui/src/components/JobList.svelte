<script lang="ts">
  // Queue and history: live progress, cancel, logs, and where the result went (§6.5).
  // Shown in the Jobs drawer; `filter` narrows it (Deliver shows only renders).
  import { api, type Job } from "../lib/api";
  import { links } from "../lib/router.svelte";
  import Icon from "./Icon.svelte";
  import { openAnchorReview, openLiveRevampPreview, reportError, store } from "../lib/state.svelte";
  import { formatDuration } from "../lib/time";

  let { filter }: { filter?: (j: Job) => boolean } = $props();

  let open = $state<Record<string, boolean>>({});
  const shown = $derived(filter ? store.jobs.filter(filter) : store.jobs);
  const finished = $derived(shown.filter((j) => j.state !== "running" && j.state !== "queued"));
  async function clear() {
    try {
      // A filtered list (Deliver's renders) clears only what it shows.
      if (filter) for (const j of finished) await api.removeJob(j.id);
      else await api.clearJobs();
    } catch (e) {
      reportError(e);
    }
  }
  let logs = $state<Record<string, string>>({});

  function elapsed(j: Job, clock: number) {
    if (!j.started) return null;
    const end = j.finished ? Date.parse(j.finished) : clock;
    return (end - Date.parse(j.started)) / 1000;
  }

  function fraction(j: Job): number | null {
    if (j.candidates) return j.candidates.done / j.candidates.total;
    if (j.progress?.total_sec) return Math.min(1, j.progress.processed_sec / j.progress.total_sec);
    return null;
  }

  let now = $state(Date.now());
  $effect(() => {
    const t = setInterval(() => (now = Date.now()), 1000);
    return () => clearInterval(t);
  });

  async function refreshLog(id: string) {
    try {
      logs[id] = await api.jobLog(id);
    } catch (e) {
      reportError(e);
    }
  }
  $effect(() => {
    const ids = Object.keys(open).filter((id) => open[id]);
    ids.forEach(refreshLog);
    const t = setInterval(() => {
      for (const id of ids) {
        if (store.jobs.find((j) => j.id === id)?.state === "running") void refreshLog(id);
      }
    }, 2000);
    return () => clearInterval(t);
  });

  const outputName = (j: Job) => j.result?.output?.split("/").pop() ?? null;
  const copy = (text: string) => navigator.clipboard.writeText(text);

  function liveCheckpointFor(j: Job) {
    if (j.type !== "revamp_video" || j.state !== "running") return null;
    if (j.checkpoint?.completed_blocks) return j.checkpoint;
    const src = (store.library?.sources ?? []).find((s) => s.id === j.meta?.source_id);
    const start = Number(j.meta?.start_sec ?? -1);
    const hit = (src?.revamps ?? []).find(
      (r) =>
        r.exists &&
        (r.status === "in_progress" || r.id.startsWith("revamp_live_snapshot_")) &&
        Math.abs(r.start_sec - start) <= 1.0 &&
        (r.completed_blocks ?? 0) > 0,
    );
    if (!hit) return null;
    return {
      revamp_id: hit.id,
      source_id: hit.source_id,
      completed_blocks: hit.completed_blocks ?? 1,
      total_blocks: hit.total_blocks ?? 1,
      completed_sec: hit.duration_sec,
      total_sec: hit.requested_duration_sec ?? hit.duration_sec,
      restored_path: hit.restored_path,
      preview_rev: hit.preview_rev ?? hit.completed_blocks ?? 1,
    };
  }

  function resumableRevampFor(j: Job) {
    if (j.type !== "revamp_video" || j.state === "running" || j.state === "queued" || j.state === "done") return null;
    const runId: string | null = j.result?.results?.id ?? j.meta?.resume_run_id ?? null;
    if (!runId) return null;
    for (const s of store.library?.sources ?? []) {
      const hit = (s.revamps ?? []).find((r) => r.id === runId && r.resumable);
      if (hit) return hit;
    }
    return null;
  }

  async function resumeRevampJob(j: Job) {
    const r = resumableRevampFor(j);
    if (!r) return;
    try {
      await api.submit({
        type: "revamp_video",
        source_id: r.source_id,
        resume_run_id: r.id,
        start_sec: r.start_sec,
        duration_sec: r.requested_duration_sec ?? r.duration_sec,
        preset: r.preset,
        stabilize: r.stabilize,
        white_balance: r.white_balance,
        crop_pillarbox: r.crop_pillarbox ?? true,
        block_sec: r.block_sec ?? 10,
        stills_dir: r.stills_dir ?? undefined,
        tag: r.tag,
      });
    } catch (e) {
      reportError(e);
    }
  }
</script>

<div class="col list">
  {#if !store.connected}<span class="warn small">Reconnecting to the server…</span>{/if}
  {#if finished.length}
    <div class="row head">
      <span class="faint small">{shown.length - finished.length} waiting or running · {finished.length} finished</span>
      <span class="spacer"></span>
      <button class="small" onclick={clear}>Clear finished</button>
    </div>
  {/if}
  {#each shown as j (j.id)}
    {@const f = fraction(j)}
    {@const secs = elapsed(j, now)}
    <div class="card col job">
      <div class="row">
        <span class="chip {j.state}">{j.cancel_requested ? "cancelling" : j.state}</span>
        <button class="link title ellipsis" onclick={() => (open[j.id] = !open[j.id])}>{j.title}</button>
        <span class="spacer"></span>
        {#if secs !== null}<span class="faint small">{formatDuration(secs)}</span>{/if}
        {#if j.state === "running"}
          {@const cp = liveCheckpointFor(j)}
          {#if cp}
            <button class="small primary"
                    title="Watch the {Math.round(cp.completed_sec)} s completed so far side-by-side against the original while the rest keeps revamping"
                    onclick={() => openLiveRevampPreview(cp.revamp_id, cp.source_id, j.id)}>
              Preview so far ({Math.round(cp.completed_sec)}/{Math.round(cp.total_sec)} s)…
            </button>
          {/if}
          <button class="small danger" disabled={j.cancel_requested} onclick={() => api.cancel(j.id).catch(reportError)}>Cancel</button>
        {:else if j.state === "queued"}
          <button class="small danger" title="Take it off the queue" onclick={() => api.removeJob(j.id).catch(reportError)}>Remove</button>
        {:else}
          {@const resumable = resumableRevampFor(j)}
          {#if resumable}
            <button class="small primary" title="Continue from the last saved checkpoint block" onclick={() => resumeRevampJob(j)}>
              Resume ({Math.round(resumable.duration_sec)}/{Math.round(resumable.requested_duration_sec ?? resumable.duration_sec)} s)
            </button>
          {/if}
          <button class="small" onclick={() => api.retry(j.id).catch(reportError)}>Run again</button>
        {/if}
        {#if j.state === "done" && j.type === "anchor_faces_analyze" && j.meta?.base_revamp_id}
          <button class="small primary" onclick={() => openAnchorReview(String(j.meta.base_revamp_id))}>Review matches…</button>
        {:else if (j.state === "done" || (j.type === "revamp_video" && j.result?.output)) && (j.type === "export" || j.type === "export_scene" || j.type === "revamp_video" || j.type === "anchor_faces") && j.result?.output}
          <button class="small" onclick={() => api.reveal(j.result!.output).catch(reportError)}>Reveal</button>
          <button class="small" onclick={() => copy(j.result!.output)} title="Copy file path: {j.result!.output}">Copy path</button>
        {:else if j.state === "done" && outputName(j) && j.type !== "anchor_faces_analyze" && j.type !== "anchor_faces" && j.type !== "export_scene"}
          <a href={links.output(outputName(j)!)}><button class="small primary">Compare</button></a>
        {/if}
        {#if j.state !== "running" && j.state !== "queued"}
          <button class="icon ghost" title="Remove from the list" aria-label="Remove from the list"
                  onclick={() => api.removeJob(j.id).catch(reportError)}><Icon name="x" size={14} /></button>
        {/if}
      </div>
      {#if j.state === "running"}
        <div class="row small">
          {#if j.step}<span class="dim">[{j.step.index}/{j.step.total}] {j.step.title}</span>{/if}
          {#if f !== null}<span class="mono ok">{Math.round(f * 100)}%</span>{/if}
          {#if j.candidates}<span class="dim">tuning {j.candidates.window}: candidate {j.candidates.done}/{j.candidates.total}</span>{/if}
          <span class="spacer"></span>
          {#if j.progress?.eta_sec != null && j.progress.eta_sec > 1}<span class="faint">ETA {formatDuration(j.progress.eta_sec)}</span>{/if}
          {#if j.progress?.prefix && j.progress.prefix !== j.progress.speed}
            <span class="faint">{j.progress.prefix}</span>
          {:else if j.progress?.speed}
            <span class="faint">{j.progress.speed}</span>
          {/if}
        </div>
        <progress class:indeterminate={f === null} max="1" value={f ?? undefined}></progress>
        {#if j.type === "revamp_video"}
          {@const cp = liveCheckpointFor(j)}
          {#if cp}
            <div class="row small">
              <span class="ok">✓ {cp.completed_blocks}/{cp.total_blocks} checkpoint blocks saved · {Math.round(cp.completed_sec)} of {Math.round(cp.total_sec)} s ready to preview</span>
              <span class="spacer"></span>
              <button class="link small" onclick={() => openLiveRevampPreview(cp.revamp_id, cp.source_id, j.id)}>Open side-by-side preview…</button>
            </div>
          {:else}
            <div class="faint small">
              Checkpointing every {j.meta?.block_sec ?? 10} s — first preview snippet will become viewable here as soon as block 1 finishes.
            </div>
          {/if}
        {/if}
      {/if}
      {#if j.error && j.state !== "done"}<div class="error-box small">{j.error}</div>{/if}
      {#if open[j.id]}
        <div class="col details">
          {#if j.display}
            <div class="row"><code class="cmd grow">{j.display}</code><button class="small" onclick={() => copy(j.display!)}>Copy</button></div>
          {/if}
          {#each j.messages.filter((m) => m.level !== "info") as m}
            <div class="small {m.level === 'warning' ? 'warn' : m.level === 'error' ? 'danger' : 'ok'}">{m.text}</div>
          {/each}
          <pre class="log">{logs[j.id] ?? "…"}</pre>
        </div>
      {/if}
    </div>
  {:else}
    <div class="dim empty">No jobs yet.</div>
  {/each}
</div>

<style>
  .list { gap: 6px; }
  .job { gap: 6px; padding: 8px 12px; }
  .empty { padding: 12px; }
  .title { color: var(--text); font-weight: 500; text-align: left; max-width: 70%; }
  .small { font-size: 12.5px; }
  .grow { flex: 1; }
  progress { width: 100%; }
  .cmd { display: block; word-break: break-all; color: var(--text-dim); }
  .log {
    max-height: 320px; overflow: auto; background: var(--bg-sunken); padding: 8px 10px; margin: 0;
    border-radius: var(--radius); font-size: 11.5px; white-space: pre-wrap; word-break: break-all;
  }
</style>
