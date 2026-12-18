<script lang="ts">
  // Two-step modal for applying still-photo-anchored face restoration onto an existing revamped HD video:
  // Step 1: Pick a folder of high-res still photos & run fast Analyze.
  // Step 2: Review "Taking faces of X from photos A, B, C..." (rename, include/exclude, merge, exclude stills) & Apply.
  import { onMount, untrack } from "svelte";
  import { api, media, type FaceAnalysisReview, type Job, type VideoRevamp } from "../lib/api";
  import { revampLabel } from "../lib/edit";
  import { loadPref, savePref } from "../lib/prefs";
  import { store } from "../lib/state.svelte";
  import { formatClock, formatDuration } from "../lib/time";
  import FolderBrowser from "../components/FolderBrowser.svelte";
  import Icon from "../components/Icon.svelte";

  let {
    revamp,
    onclose,
    onqueued,
  }: {
    revamp: VideoRevamp;
    onclose: () => void;
    onqueued: (job: Job) => void;
  } = $props();

  let dialogEl = $state<HTMLDialogElement | null>(null);
  let stillsDir = $state<string>(loadPref("revamp.stillsDir", untrack(() => revamp.stills_dir ?? "")));
  $effect(() => {
    if (stillsDir.trim()) savePref("revamp.stillsDir", stillsDir.trim());
  });
  let rescanGallery = $state(false);
  let browsing = $state(false);
  let error = $state<string | null>(null);

  // Live Analyze job tracking
  let analyzeJobId = $state<string | null>(null);
  const analyzeJob = $derived(analyzeJobId ? store.jobs.find((j) => j.id === analyzeJobId) ?? null : null);
  let review = $state<FaceAnalysisReview | null>(null);

  // Per-person review decisions
  interface PersonDecision {
    person_id: string;
    display_name: string;
    enabled: boolean;
    merge_ids: string[];
    excluded_filenames: string[];
  }
  let decisions = $state<Record<string, PersonDecision>>({});
  let mouthPreservePct = $state<number>(42);
  let customTag = $state<string>("");
  let applying = $state(false);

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

  function initDecisions(rev: FaceAnalysisReview) {
    const next: Record<string, PersonDecision> = {};
    for (const p of rev.people) {
      next[p.person_id] = {
        person_id: p.person_id,
        display_name: p.display_name,
        enabled: p.enabled_default,
        merge_ids: [...p.default_merge_ids],
        excluded_filenames: [],
      };
    }
    decisions = next;
  }

  // Watch the Analyze job in store.jobs; automatically load review.json when done
  $effect(() => {
    const j = analyzeJob;
    if (!j || review) return;
    if (j.state === "done") {
      const res = j.result?.results as FaceAnalysisReview | undefined;
      if (res && res.analysis_id) {
        review = res;
        initDecisions(res);
      } else {
        error = "Face scan completed without an analysis payload.";
      }
      analyzeJobId = null;
    } else if (j.state === "failed" || j.state === "cancelled" || j.state === "lost") {
      error = j.error || `Face scan ${j.state}.`;
      analyzeJobId = null;
    }
  });

  async function pickFolder() {
    if (store.native) {
      try {
        const res = await api.pick("dir", stillsDir || "~");
        if (res.path) stillsDir = res.path;
        return;
      } catch {
        // Fall through to in-page FolderBrowser
      }
    }
    browsing = true;
  }

  async function startAnalyze(ev: SubmitEvent) {
    ev.preventDefault();
    if (!stillsDir.trim() || analyzeJobId) return;
    error = null;
    review = null;
    try {
      const job = await api.submit({
        type: "anchor_faces_analyze",
        base_revamp_id: revamp.id,
        stills_dir: stillsDir.trim(),
        rescan_gallery: rescanGallery,
      });
      analyzeJobId = job.id;
    } catch (e: any) {
      error = e?.message ?? String(e);
    }
  }

  function toggleMerge(pid: string, mergeId: string) {
    const d = decisions[pid];
    if (!d) return;
    d.merge_ids = d.merge_ids.includes(mergeId)
      ? d.merge_ids.filter((x) => x !== mergeId)
      : [...d.merge_ids, mergeId];
  }

  function toggleExcludePhoto(pid: string, filename: string) {
    const d = decisions[pid];
    if (!d) return;
    d.excluded_filenames = d.excluded_filenames.includes(filename)
      ? d.excluded_filenames.filter((x) => x !== filename)
      : [...d.excluded_filenames, filename];
  }

  function attributionLine(p: FaceAnalysisReview["people"][number], d: PersonDecision | undefined): string {
    const name = d?.display_name.trim() || p.display_name;
    const excl = new Set(d?.excluded_filenames ?? []);
    const activePhotos = p.source_photos.filter((f) => !excl.has(f.filename)).map((f) => f.filename);
    const mergedCount = (d?.merge_ids ?? []).reduce((sum, mid) => {
      const m = p.suggested_merges.find((x) => x.person_id === mid);
      return sum + (m?.num_photos ?? 0);
    }, 0);
    const totalCount = Math.max(activePhotos.length, p.total_source_photos - excl.size) + mergedCount;
    const sample = activePhotos.slice(0, 4).join(", ");
    const more = totalCount > 4 ? ` (+${totalCount - 4} more)` : "";
    return `Taking faces of ${name} (${p.track_ids.length} track${p.track_ids.length === 1 ? "" : "s"}, ${p.total_duration_sec.toFixed(1)} s) from ${totalCount} photo${totalCount === 1 ? "" : "s"}: ${sample}${more}`;
  }

  const enabledFaceFrames = $derived.by(() => {
    if (!review) return 0;
    return review.people.reduce((sum, p) => sum + (decisions[p.person_id]?.enabled ? p.face_frames : 0), 0);
  });
  const enabledPeopleCount = $derived.by(() => {
    if (!review) return 0;
    return review.people.filter((p) => decisions[p.person_id]?.enabled).length;
  });
  const estApplySec = $derived(
    enabledFaceFrames > 0 ? Math.round(enabledFaceFrames * (review?.s_per_face ?? 0.27) + 12) : 0,
  );

  async function applyAnchoring() {
    if (!review || !enabledPeopleCount || applying) return;
    applying = true;
    error = null;
    try {
      const job = await api.submit({
        type: "anchor_faces",
        base_revamp_id: revamp.id,
        analysis_id: review.analysis_id,
        decisions: {
          people: Object.values(decisions),
          mouth_preserve: Math.max(0, Math.min(0.85, mouthPreservePct / 100)),
          tag: customTag.trim() || null,
        },
      });
      dialogEl?.close("queued");
      onqueued(job);
    } catch (e: any) {
      error = e?.message ?? String(e);
    } finally {
      applying = false;
    }
  }

  function handleClose() {
    if (dialogEl) dialogEl.returnValue = "";
    onclose();
  }
</script>

<dialog
  bind:this={dialogEl}
  aria-labelledby="anchor-faces-title"
  {...({ closedby: "any" } as any)}
  onclose={handleClose}
>
  <header class="dlg-head row">
    <h1 id="anchor-faces-title">
      Anchor faces from photos · {formatClock(revamp.start_sec, false)}–{formatClock(revamp.end_sec, false)}
    </h1>
    <span class="chip">{revampLabel(revamp)}</span>
    <span class="spacer"></span>
    <button type="button" class="icon ghost" aria-label="Close" title="Close (Esc)" onclick={() => dialogEl?.close()}>
      <Icon name="x" />
    </button>
  </header>

  <div class="dlg-body col">
    {#if !review}
      <!-- Step 1: Pick reference stills folder & scan -->
      <p class="dim hint">
        Matches faces in this revamped HD video against high-resolution still photos from the event, then lets you verify
        <strong>which photos are used for each person</strong> before applying. Creates a new photo-anchored version
        alongside your existing revamp (without re-running FlashVSR).
      </p>

      <form class="col step1" onsubmit={startAnalyze}>
        <label class="col field">
          <span class="dim">High-resolution still photos folder</span>
          <div class="row folder-row">
            <input type="text" class="grow mono" placeholder="/Users/ofir/Documents/Wedding Yossi and Rachel"
                   bind:value={stillsDir} spellcheck="false" disabled={!!analyzeJobId} />
            <button type="button" onclick={pickFolder} disabled={!!analyzeJobId}>Browse…</button>
          </div>
        </label>

        <label class="row small toggle-line">
          <input type="checkbox" bind:checked={rescanGallery} disabled={!!analyzeJobId} />
          <span class="dim">Force re-scan photo folder (otherwise cached index is reused automatically)</span>
        </label>

        {#if analyzeJob}
          <div class="card col progress-box">
            <div class="row small">
              <span class="strong">
                {analyzeJob.step ? `[${analyzeJob.step.index}/${analyzeJob.step.total}] ${analyzeJob.step.title}` : "Waiting in job queue…"}
              </span>
              <span class="spacer"></span>
              <span class="faint">{analyzeJob.state}</span>
            </div>
            <progress class="indeterminate"></progress>
            {#if analyzeJob.messages.length}
              <div class="faint small">{analyzeJob.messages[analyzeJob.messages.length - 1].text}</div>
            {/if}
          </div>
        {/if}

        {#if error}<div class="error-box">{error}</div>{/if}

        <footer class="dlg-foot row">
          <span class="faint small">Step 1 of 2 · Fast scan (~2 s per video second; stills cached once)</span>
          <span class="spacer"></span>
          <button type="button" onclick={() => dialogEl?.close()}>Cancel</button>
          <button type="submit" class="primary" disabled={!stillsDir.trim() || !!analyzeJobId}>
            {analyzeJobId ? "Scanning faces…" : "Scan & match faces"}
          </button>
        </footer>
      </form>
    {:else}
      <!-- Step 2: Interactive Photo Attribution Review -->
      <div class="row summary-bar">
        <span class="strong">Step 2 of 2 · Verify matched faces &amp; source photos</span>
        <span class="spacer"></span>
        <span class="faint small">
          {review.tracks_matched} matched track{review.tracks_matched === 1 ? "" : "s"}
          {#if review.tracks_unmatched} · {review.tracks_unmatched} background/unmatched left untouched{/if}
        </span>
      </div>

      {#if review.people.length === 0}
        <div class="card col empty-box">
          <p>No faces in this stretch matched any person in <span class="mono">{review.stills_dir}</span>.</p>
          <p class="dim small">Try choosing a different photos folder or checking that the people in this clip appear in at least 2 stills.</p>
        </div>
      {:else}
        <div class="col people-list">
          {#each review.people as p (p.person_id)}
            {@const d = decisions[p.person_id]}
            <div class="card col person-card" class:disabled={!d?.enabled}>
              <div class="row person-head">
                <label class="row check-wrap">
                  <input type="checkbox" bind:checked={d.enabled} />
                  <input type="text" class="name-input" bind:value={d.display_name} aria-label="Person name"
                         placeholder={p.person_id} maxlength="40" />
                </label>
                <span class="chip">{p.face_frames} face frames · {p.total_duration_sec.toFixed(1)} s</span>
                <span class="faint small">match {Math.round(p.mean_match_sim * 100)}%</span>
                {#if p.disabled_reason}
                  <span class="warn small">· {p.disabled_reason}</span>
                {/if}
              </div>

              <div class="attr-line small">{attributionLine(p, d)}</div>

              <div class="row thumbs-strip">
                <div class="col thumb-group">
                  <span class="tiny faint">In video</span>
                  <div class="row thumb-row">
                    {#each p.track_thumbs.slice(0, 3) as tp (tp)}
                      <img class="face-thumb video-thumb" src={media.file(tp)} alt="Video face crop" />
                    {/each}
                  </div>
                </div>
                <div class="vdiv"></div>
                <div class="col thumb-group grow">
                  <span class="tiny faint">Reference photos (click any to exclude/include)</span>
                  <div class="row thumb-row scroll-thumbs">
                    {#each p.source_photos as ph (ph.filename)}
                      {@const excluded = d.excluded_filenames.includes(ph.filename)}
                      <button type="button" class="photo-btn" class:excluded
                              title="{ph.filename} (yaw {ph.yaw}°) — click to {excluded ? 'include' : 'exclude'}"
                              onclick={() => toggleExcludePhoto(p.person_id, ph.filename)}>
                        <img class="face-thumb" src={media.file(ph.thumb_path)} alt={ph.filename} />
                        <span class="tiny ellipsis fname">{ph.filename}</span>
                      </button>
                    {/each}
                  </div>
                </div>
              </div>

              {#if p.suggested_merges.length}
                <div class="col merges">
                  {#each p.suggested_merges as m (m.person_id)}
                    {@const checked = d.merge_ids.includes(m.person_id)}
                    <label class="row small merge-row">
                      <input type="checkbox" {checked} onchange={() => toggleMerge(p.person_id, m.person_id)} />
                      <span>
                        Also include <strong>{m.num_photos} photos</strong> from <span class="mono">{m.display_name}</span>
                        <span class="faint">({Math.round(m.mean_sim * 100)}% match — e.g. frontal + profile angles)</span>
                      </span>
                      <span class="row merge-thumbs">
                        {#each m.sample_thumbs as mt (mt)}
                          <img class="mini-thumb" src={media.file(mt)} alt="" />
                        {/each}
                      </span>
                    </label>
                  {/each}
                </div>
              {/if}
            </div>
          {/each}
        </div>

        <div class="row options-bar">
          <label class="row small opt-field" title="Blends natural talking lip motion from the revamped HD video to avoid speech jitter">
            <span class="dim">Speech lip preservation</span>
            <input type="range" min="0" max="75" step="5" bind:value={mouthPreservePct} />
            <span class="mono">{mouthPreservePct}%</span>
          </label>
          <label class="row small opt-field grow">
            <span class="dim">Label</span>
            <input type="text" class="grow" placeholder="anchored faces" bind:value={customTag} maxlength="40" />
          </label>
          {#if estApplySec > 0}
            <span class="est-badge mono">Est. ~{formatDuration(estApplySec)}</span>
          {/if}
        </div>
      {/if}

      {#if error}<div class="error-box">{error}</div>{/if}

      <footer class="dlg-foot row">
        <button type="button" onclick={() => { review = null; error = null; }}>← Change folder</button>
        <span class="faint small">Saves a new photo-anchored version · base revamp is kept intact</span>
        <span class="spacer"></span>
        <button type="button" onclick={() => dialogEl?.close()}>Cancel</button>
        <button type="button" class="primary" disabled={!enabledPeopleCount || applying} onclick={applyAnchoring}>
          {applying ? "Starting…" : `Apply face anchoring (${enabledPeopleCount} ${enabledPeopleCount === 1 ? "person" : "people"}${estApplySec ? ` · ~${formatDuration(estApplySec)}` : ""})`}
        </button>
      </footer>
    {/if}
  </div>

  {#if browsing}
    <FolderBrowser
      mode="dir"
      start={stillsDir || "~"}
      title="Choose high-res still photos folder"
      onpick={(p) => { stillsDir = p; browsing = false; }}
      onclose={() => (browsing = false)}
    />
  {/if}
</dialog>

<style>
  dialog {
    padding: 0;
    margin: auto;
    width: min(860px, 95vw);
    max-height: 92vh;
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
  dialog:modal { overscroll-behavior: contain; }
  dialog::backdrop {
    background: rgb(0 0 0 / 0.65);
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
    padding: 14px 16px 16px;
    gap: 12px;
    overflow: auto;
    min-height: 0;
  }
  .hint { margin: 0; font-size: 12px; line-height: 1.45; }
  .step1 { gap: 12px; }
  .field { gap: 4px; }
  .folder-row { gap: 8px; }
  .toggle-line { gap: 6px; cursor: pointer; }
  .progress-box { gap: 6px; padding: 10px 12px; background: var(--bg-sunken); }
  .summary-bar { gap: 8px; }
  .strong { font-weight: 600; }
  .people-list { gap: 10px; max-height: 52vh; overflow: auto; padding-right: 2px; }
  .person-card { padding: 10px 12px; gap: 8px; background: var(--bg-raised); border: 1px solid var(--border); }
  .person-card.disabled { opacity: 0.58; }
  .person-head { gap: 8px; flex-wrap: wrap; }
  .check-wrap { gap: 6px; }
  .name-input { width: 150px; font-weight: 600; padding: 2px 6px; }
  .attr-line { color: var(--accent); line-height: 1.35; }
  .thumbs-strip { gap: 10px; align-items: flex-start; }
  .thumb-group { gap: 4px; min-width: 0; }
  .thumb-row { gap: 6px; align-items: flex-start; }
  .scroll-thumbs { overflow-x: auto; padding-bottom: 4px; }
  .vdiv { width: 1px; align-self: stretch; background: var(--border); flex: none; }
  .face-thumb {
    width: 64px; height: 64px; object-fit: cover; border-radius: 3px;
    border: 1px solid var(--border); background: #000; display: block;
  }
  .video-thumb { border-color: #9b72f2; }
  .photo-btn {
    display: flex; flex-direction: column; align-items: center; gap: 2px;
    padding: 2px; background: none; border: 1px solid transparent; border-radius: 3px;
    width: 70px; flex: none; cursor: pointer;
  }
  .photo-btn:hover { border-color: var(--accent); background: var(--bg-hover); }
  .photo-btn.excluded { opacity: 0.35; border-color: var(--danger); }
  .photo-btn.excluded .fname { text-decoration: line-through; color: var(--danger); }
  .fname { width: 66px; text-align: center; color: var(--text-faint); }
  .merges { gap: 6px; padding-top: 6px; border-top: 1px solid var(--border); }
  .merge-row { gap: 8px; cursor: pointer; flex-wrap: wrap; }
  .merge-thumbs { gap: 3px; }
  .mini-thumb { width: 28px; height: 28px; object-fit: cover; border-radius: 2px; border: 1px solid var(--border); }
  .options-bar {
    gap: 14px; flex-wrap: wrap; padding: 8px 10px;
    background: var(--bg-sunken); border: 1px solid var(--border); border-radius: var(--radius);
  }
  .opt-field { gap: 6px; }
  .est-badge { color: var(--ok); font-weight: 600; font-size: 12px; }
  .empty-box { padding: 16px; gap: 6px; background: var(--bg-sunken); }
  .dlg-foot { padding-top: 8px; border-top: 1px solid var(--border); gap: 8px; }
  .grow { flex: 1; min-width: 0; }
  .small { font-size: 11px; }
  .tiny { font-size: 10px; }
</style>
