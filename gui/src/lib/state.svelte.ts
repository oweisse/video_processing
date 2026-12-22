// App-wide state: the open project and the job list, kept live over SSE.
import { api, type Job, type Library, type Output, type Source, type VideoRevamp } from "./api";
import { shell } from "./router.svelte";

export interface ToastAction {
  label: string;
  run: () => void;
}

export const store = $state({
  native: false,
  version: "",
  library: null as Library | null,
  jobs: [] as Job[],
  connected: false,
  error: null as string | null,
  toasts: [] as { id: number; text: string; level: "info" | "error"; action?: ToastAction }[],
  // The project Media is showing, if any: videos added there (or dropped on the window
  // meanwhile) go into it too.
  mediaProject: null as string | null,
});

let toastId = 0;
export function toast(text: string, level: "info" | "error" = "info", action?: ToastAction) {
  const id = ++toastId;
  store.toasts.push({ id, text, level, action });
  setTimeout(() => {
    store.toasts = store.toasts.filter((t) => t.id !== id);
  }, level === "error" || action ? 8000 : 4000);
}

/** Tell the user a job was queued, with a way to see the queue. */
export function queued(job: Job) {
  toast(`Queued: ${job.title}`, "info", { label: "Show queue", run: () => (shell.jobsOpen = true) });
}

export function reportError(e: unknown) {
  toast(e instanceof Error ? e.message : String(e), "error");
}

export async function loadLibrary(rescan = false) {
  try {
    store.library = rescan ? await api.rescan() : await api.library();
    store.error = null;
  } catch (e) {
    store.error = e instanceof Error ? e.message : String(e);
  }
}

export async function loadJobs() {
  try {
    store.jobs = await api.jobs();
  } catch (e) {
    reportError(e);
  }
}

const FINISHED = new Set(["done", "failed", "cancelled", "lost"]);

function upsert(job: Job | { id: string; removed: true }) {
  if ("removed" in job) {
    store.jobs = store.jobs.filter((j) => j.id !== job.id);
    return;
  }
  const i = store.jobs.findIndex((j) => j.id === job.id);
  const before = i >= 0 ? store.jobs[i] : null;
  if (i >= 0) store.jobs[i] = { ...store.jobs[i], ...job };
  else store.jobs = [job, ...store.jobs];
  if (FINISHED.has(job.state) && before && !FINISHED.has(before.state)) {
    if (job.state === "done" && job.type === "anchor_faces_analyze" && job.meta?.base_revamp_id) {
      const rid = String(job.meta.base_revamp_id);
      toast(`Face matches ready: ${job.title}`, "info", {
        label: "Review matches…",
        run: () => void openAnchorReview(rid),
      });
    } else if (job.state === "done") toast(`Finished: ${job.title}`);
    else if (job.state === "failed") toast(`Failed: ${job.title}`, "error");
    void loadLibrary();
  } else if (
    job.state === "running" &&
    job.type === "revamp_video" &&
    job.checkpoint?.completed_blocks &&
    !(before?.checkpoint?.completed_blocks)
  ) {
    const cp = job.checkpoint;
    toast(
      `First revamp snippet ready: ${Math.round(cp.completed_sec)} of ${Math.round(cp.total_sec)} s (block ${cp.completed_blocks}/${cp.total_blocks})`,
      "info",
      { label: "Preview so far…", run: () => void openLiveRevampPreview(cp.revamp_id, cp.source_id, job.id) },
    );
  }
}

// A project changed on disk (saved by another tab, or clips pointed away from a deleted
// or renamed version): open editors reload or re-apply their own edits on top.
const projectListeners = new Set<(e: { name: string; rev: number }) => void>();
export function onProjectChange(fn: (e: { name: string; rev: number }) => void) {
  projectListeners.add(fn);
  return () => projectListeners.delete(fn);
}

let source: EventSource | null = null;
export function connectEvents() {
  source?.close();
  source = new EventSource("/api/events");
  source.addEventListener("open", () => {
    store.connected = true;
    void loadJobs();
  });
  source.addEventListener("job", (ev) => upsert(JSON.parse((ev as MessageEvent).data)));
  source.addEventListener("project", (ev) => {
    const e = JSON.parse((ev as MessageEvent).data);
    projectListeners.forEach((f) => f(e));
  });
  source.addEventListener("error", () => {
    store.connected = false;
  });
}

// ------------------------------------------------------------------ lookups
export function findOutput(name: string): { output: Output; source: Source | null } | null {
  const lib = store.library;
  if (!lib) return null;
  for (const s of lib.sources) {
    const o = s.outputs.find((o) => o.file === name);
    if (o) return { output: o, source: s };
  }
  const o = lib.unknown.find((o) => o.file === name);
  return o ? { output: o, source: null } : null;
}

export function findPlan(path: string) {
  for (const s of store.library?.sources ?? []) {
    const plan = s.plans.find((p) => p.path === path);
    if (plan) return { plan, source: s };
  }
  return null;
}

export function sourceById(id: string | undefined) {
  return store.library?.sources.find((s) => s.id === id) ?? null;
}

export function activeJobs() {
  return store.jobs.filter((j) => j.state === "running" || j.state === "queued");
}

/** Queue preparing (editing copy, thumbnails, waveform, scene changes) for the videos not prepared or
 *  being prepared yet; returns how many were queued. */
export async function prepareVideos(sources: Source[]): Promise<number> {
  const busy = new Set(
    store.jobs.filter((j) => j.type === "prep" && (j.state === "queued" || j.state === "running")).map((j) => j.meta?.source_id),
  );
  const todo = sources.filter((s) => s.exists && !(s.prep?.proxy && s.prep?.thumbs) && !busy.has(s.id));
  for (const s of todo) {
    try {
      await api.submit({ type: "prep", source_id: s.id, kinds: ["proxy", "thumbs", "peaks", "scenes"] });
    } catch (e) {
      reportError(e);
    }
  }
  if (todo.length) toast(`Preparing ${todo.length} video${todo.length === 1 ? "" : "s"} for editing, one after another`, "info",
    { label: "Show queue", run: () => (shell.jobsOpen = true) });
  return todo.length;
}

export const livePreview = $state<{
  current: { revamp: VideoRevamp; sourceId: string; jobId: string } | null;
}>({ current: null });

export async function openLiveRevampPreview(revampId: string, sourceId: string, jobId: string) {
  try {
    const revamp = await api.revamp(revampId);
    livePreview.current = { revamp, sourceId, jobId };
  } catch (e) {
    reportError(e);
  }
}

export async function refreshLiveRevampPreview(): Promise<VideoRevamp | null> {
  const cur = livePreview.current;
  if (!cur) return null;
  try {
    const revamp = await api.revamp(cur.revamp.id);
    livePreview.current = { ...cur, revamp };
    return revamp;
  } catch (e) {
    reportError(e);
    return null;
  }
}

export function closeLiveRevampPreview() {
  livePreview.current = null;
}

export const anchorReview = $state<{ revamp: VideoRevamp | null }>({ revamp: null });

export async function openAnchorReview(baseRevampId: string) {
  try {
    const rev = await api.revamp(baseRevampId);
    anchorReview.revamp = rev;
  } catch (e) {
    reportError(e);
  }
}

export function closeAnchorReview() {
  anchorReview.revamp = null;
}

/** Queue fast scene-change detection for one or more videos. */
export async function findScenesFor(sources: Source[]): Promise<number> {
  const busy = new Set(
    store.jobs
      .filter((j) => j.type === "prep" && (j.state === "queued" || j.state === "running") && (j.meta?.kinds ?? []).includes("scenes"))
      .map((j) => j.meta?.source_id),
  );
  const todo = sources.filter((s) => s.exists && !busy.has(s.id));
  for (const s of todo) {
    try {
      await api.submit({ type: "prep", source_id: s.id, kinds: ["scenes"] });
    } catch (e) {
      reportError(e);
    }
  }
  if (todo.length) {
    toast(
      todo.length === 1
        ? `Finding scene changes in ${todo[0].name}…`
        : `Finding scene changes in ${todo.length} videos…`,
      "info",
    );
  }
  return todo.length;
}

/** Several files from the native dialog: undefined in a plain browser, [] when cancelled. */
export async function nativePickMany(kind: "file" | "audio", start?: string): Promise<string[] | undefined> {
  if (!store.native) return undefined;
  try {
    return (await api.pick(kind, start, true)).paths;
  } catch (e) {
    reportError(e);
    return [];
  }
}

/** Add videos (files and/or a folder's videos) to the library folder; returns the added ids. */
export async function addVideos(sel: { paths?: string[]; folder?: string }): Promise<string[]> {
  try {
    const r = await api.addSources(sel);
    await loadLibrary();
    const n = r.added.length;
    toast(`Added ${n} video${n === 1 ? "" : "s"}` + (r.missing.length ? ` (${r.missing.length} not found)` : ""));
    return r.added.map((s) => s.id);
  } catch (e) {
    reportError(e);
    return [];
  }
}

/**
 * A path from the native dialog in the app window. Returns undefined in a plain
 * browser (the caller shows the in-page browser instead), null when cancelled.
 */
export async function nativePick(kind: "file" | "dir" | "audio", start?: string): Promise<string | null | undefined> {
  if (!store.native) return undefined;
  try {
    return (await api.pick(kind, start)).path;
  } catch (e) {
    reportError(e);
    return null;
  }
}
