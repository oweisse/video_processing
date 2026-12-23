// Typed access to the clean-audio-gui server (docs/gui-design.md §5.6).
import type { Cue, SubtitleDoc } from "./subtitles";

export type SourceKind = "tape" | "digital";

export interface Probe {
  probe_version?: number;
  path: string;
  id: string;
  size: number;
  duration_sec: number | null;
  creation_time?: string | null;
  video: {
    codec: string; width: number; height: number; fps: number | null; field_order: string;
    pix_fmt?: string; bit_rate?: number | null; sar?: number; profile?: string | null;
    level?: number | null; time_base?: string | null; extradata_md5?: string | null;
  } | null;
  audio: { codec: string; sample_rate: number; channels: number; bit_rate?: number | null } | null;
  keyframes: { mean_interval_sec: number; max_interval_sec: number } | null;
}

export interface Window {
  requested_start_sec: number;
  requested_duration_sec: number | null;
  actual_start_sec: number;
  actual_duration_sec: number | null;
  keyframe_snap_sec?: number;
}

export interface CandidateMeasure {
  atten: number | null;
  hiss: string;
  declick: number | boolean;
  separate_music?: boolean;
  music_level_db?: number | null;
  fidelity: number | null;
  speech_to_hiss: number | null;
  warble: number | null;
  clicks: number | null;
  hiss_gain_db?: number | null;
  click_gain_db?: number | null;
  score?: number | null;
  qualifies?: boolean;
  noise_sample_suspect?: boolean;
}

export interface AutotuneRecord {
  cache?: string;
  window?: string;
  reused?: boolean;
  chosen_by?: "user";
  candidate_index?: number;
  picked?: Partial<CandidateMeasure>;
  music_bed?: { level_db: number | null } | null;
  candidates_tried?: number;
}

export interface Output {
  file: string;
  path: string;
  exists: boolean;
  sidecar: string | null;
  created: string | null;
  window: Window | null;
  label: string | null;
  tag: string | null;
  params: Record<string, any>;
  results: { autotune?: AutotuneRecord; final_lufs?: number; lufs_before_normalize?: number; [k: string]: any };
  reproduce: string | null;
  size: number | null;
  kind: "video" | "audio" | "compare";
  source_path: string | null;
}

export interface CandidateFiles {
  dir: string;
  source: { file: string; lufs: number | null };
  candidates: { file: string; lufs: number | null }[];
}

export interface PlanWindow {
  label: string;
  start_sec: number;
  end_sec: number;
  picked: CandidateMeasure;
  runner_up: CandidateMeasure | null;
  candidates: CandidateMeasure[];
  source: { speech_to_hiss: number; warble: number; clicks: number };
  music: { level_db: number | null; table?: { level_db: number | null; warble: number }[]; source_warble?: number } | null;
  candidate_files?: CandidateFiles | null;
  user_pick?: number | null;
}

export interface CandidateSetting {
  name: string;
  label: string;
  value: unknown;
  shown: string;
  origin: "candidate" | "tuning" | "default";
  applies: boolean;
  advanced: boolean;
  help: string;
}

export interface CandidateSettings {
  index: number;
  window: string;
  describe: string;
  rows: CandidateSetting[];
  render_command: string;
  explicit_command: string | null;
}

export interface StorageRow {
  id: string;
  name: string;
  exists: boolean;
  versions: number;
  tunings: number;
  revamps?: number;
  checkpoint_runs?: number;
  original: number;
  editing: number;
  tuning: number;
  rendered: number;
  revamped?: number;
  checkpoints?: number;
  subtitles: number;
  extra: number;
}

export interface StorageUsage {
  project: string | null;
  videos: StorageRow[];
  totals: {
    original: number; editing: number; tuning: number; rendered: number;
    revamped?: number; checkpoints?: number;
    subtitles: number; extra: number; project_files: number; exported: number;
  };
  trash: number;
}

export type SubtitleOp =
  | { op: "text"; id: string; text: string; lang?: "mixed" | "en" | "he" }
  | { op: "time"; id: string; start: number; end: number }
  | { op: "split"; id: string; at_char?: number; at_sec?: number }
  | { op: "merge"; id: string }
  | { op: "delete"; id: string }
  | { op: "add"; start: number; end: number; text: string }
  | { op: "clear_tr"; id: string; lang: "en" | "he" }
  | { op: "flags"; id: string; flags?: string[]; tr?: Partial<Record<"en" | "he", { flags?: string[]; src?: string }>> }
  | { op: "delete_range"; start: number; end: number }
  | { op: "put"; cue: Cue }
  | { op: "cover"; start: number; end: number };

export interface SubtitlesSetupItem { ok: boolean; label: string; detail: string; command: string; optional?: boolean }
export type SubtitlesSetup = Record<string, SubtitlesSetupItem> & { ready: { transcribe: boolean; translate: boolean } };
export interface SubtitleCompleteness { cues: number; missing: number; stale: number; translated: number; uncovered_sec: number }

export interface Plan {
  path: string;
  dir: string;
  source_path: string;
  separate_music: boolean;
  source_kind: SourceKind;
  method: number;
  criteria: { fidelity_tolerance: number; max_warble_increase: number; click_weight: number; min_fidelity: number | null };
  windows: PlanWindow[];
}

export interface FaceAttributionItem {
  person_id: string;
  display_name: string;
  summary: string;
  photo_count: number;
  sample_photos?: string[];
  total_frames?: number;
  accepted_frames?: number;
  coverage_pct?: number;
  mean_likeness?: number;
  mean_delta_gain?: number;
  change_pct?: number;
  grade?: string;
}

export interface FaceAnalysisMerge {
  person_id: string;
  display_name: string;
  num_photos: number;
  mean_sim: number;
  sample_thumbs: string[];
}

export interface FaceAnalysisPhoto {
  filename: string;
  thumb_path: string;
  yaw: number;
  sharpness: number;
}

export interface FaceAnalysisPerson {
  person_id: string;
  display_name: string;
  summary: string;
  enabled_default: boolean;
  disabled_reason: string | null;
  track_ids: number[];
  track_thumbs: string[];
  total_duration_sec: number;
  face_frames: number;
  mean_match_sim: number;
  median_face_w: number;
  suggested_merges: FaceAnalysisMerge[];
  default_merge_ids: string[];
  source_photos: FaceAnalysisPhoto[];
  total_source_photos: number;
}

export interface FaceAnalysisReview {
  analysis_id: string;
  base_revamp_id: string;
  base_video: string;
  stills_dir: string;
  gallery_dir: string;
  tracks_total: number;
  tracks_matched: number;
  tracks_unmatched: number;
  default_face_frames: number;
  est_seconds: number;
  s_per_face: number;
  people: FaceAnalysisPerson[];
}

export interface VideoRevamp {
  id: string;
  source_id: string;
  source_path: string;
  source_name: string;
  start_sec: number;
  duration_sec: number;
  end_sec: number;
  requested_duration_sec?: number;
  requested_end_sec?: number;
  fps: number;
  preset: "hq" | "fast";
  preset_label: string;
  stabilize: boolean;
  white_balance: boolean;
  crop_pillarbox?: boolean;
  block_sec?: number;
  status?: "complete" | "partial" | "in_progress";
  resumable?: boolean;
  preview_rev?: number;
  anchored_faces?: boolean;
  base_revamp_id?: string | null;
  stills_dir?: string | null;
  attribution?: FaceAttributionItem[];
  completed_blocks?: number;
  total_blocks?: number;
  completed_frames?: number;
  total_frames?: number;
  tag: string | null;
  created: string | null;
  restored_path: string;
  before_after_path: string;
  has_audio: boolean;
  has_before_after: boolean;
  before_after_mtime?: number;
  width: number;
  height: number;
  size: number | null;
  before_after_size?: number | null;
  elapsed_sec: number | null;
  exists: boolean;
  stats?: Record<string, any>;
}

export interface RevampPresetInfo {
  label: string;
  description: string;
  max_target_w: number;
  max_target_h: number;
  s_per_frame: number;
  memory_gb: number;
}

export interface RevampEstimate {
  preset: "hq" | "fast";
  preset_label: string;
  duration_sec: number;
  est_fps: number;
  est_frames: number;
  s_per_frame: number;
  est_seconds: number;
  est_label: string;
  face_est_seconds?: number;
  face_est_label?: string | null;
  include_faces?: boolean;
  memory_gb: number;
  max_target_w: number;
  max_target_h: number;
  block_sec?: number;
  est_blocks?: number;
  est_disk_gb?: number;
  free_disk_gb?: number;
  disk_ok?: boolean;
  presets: Record<"hq" | "fast", RevampPresetInfo>;
}

export interface SceneCut {
  t: number;
  score: number;
}

export interface SourceScenes {
  ready: boolean;
  version?: number;
  sample_fps?: number;
  duration_sec?: number;
  frames_scanned?: number;
  cuts: SceneCut[];
}

export interface SceneExportPreset {
  id: "whatsapp" | "balanced" | "high";
  label: string;
  max_height: number | null;
  crf: number;
  hevc_crf: number;
  audio_kbps: number;
  est_mbps: number;
  description: string;
}

export interface SceneExport {
  id: string;
  title: string;
  file: string;
  path: string;
  sidecar?: string;
  source_id: string;
  source_path: string;
  source_name: string;
  start_sec: number;
  end_sec: number;
  duration_sec: number;
  preset: "whatsapp" | "balanced" | "high";
  preset_label: string;
  codec: "h264" | "hevc";
  max_mb?: number | null;
  revamp_id?: string | null;
  picture_label: string;
  audio_label: string;
  cleaned_coverage_sec?: number;
  subtitle_lang?: "mixed" | "en" | "he" | null;
  subtitle_mode?: "none" | "burn" | "soft" | "both";
  subtitle_cues?: number;
  normalize_audio?: boolean;
  fade_sec?: number;
  width: number;
  height: number;
  fps?: number;
  size: number;
  elapsed_sec?: number;
  created: string;
  exists: boolean;
}

export interface SceneExportEstimate {
  preset: "whatsapp" | "balanced" | "high";
  preset_label: string;
  codec: "h264" | "hevc";
  width: number;
  height: number;
  duration_sec: number;
  est_bytes: number;
  est_mb: number;
  capped: boolean;
  max_mb: number | null;
  subtitles: Record<"mixed" | "en" | "he", number>;
  can_burn_subtitles: boolean;
  cleaned_coverage_sec: number;
  presets: SceneExportPreset[];
}

export interface Source {
  id: string;
  path: string;
  name: string;
  exists: boolean;
  outputs: Output[];
  plans: Plan[];
  revamps?: VideoRevamp[];
  scene_exports?: SceneExport[];
  source_kind: SourceKind | null;
  probe: Probe | null;
  prep?: { proxy: boolean; thumbs: boolean; peaks: boolean };
  scenes?: { ready: boolean; count: number } | null;
  subtitles?: {
    rev: number; coverage: [number, number][]; cues: number; edited: number; flagged: number;
    langs: Record<"en" | "he", { done: number; of: number; stale: number }>;
  } | null;
}

export interface ProjectSummary {
  name: string;
  path: string;
  modified: string | null;
  duration_sec: number;
  clips: number;
  export_path: string;
  exported: boolean;
  videos?: string[]; // its videos (source ids), in its own order
}

export interface ExportPlan {
  mode: "copy" | "encode";
  reasons: string[];
  duration: number;
  canvas: { width: number; height: number; fps: number };
  output: string;
  output_exists: boolean;
  missing?: string[]; // files the export needs that are gone
}

/** A size-budget estimate (export.py --estimate; docs/stitch-and-size-budget-plan.md §10.4). */
export interface SizeEstimate {
  key: string;
  created: string;
  mode: "copy" | "quality" | "size";
  budget_bytes: number;
  predicted_bytes: number;
  video_bps: number | null;
  source_bps: number | null;
  cap: "source" | "budget";
  codec: "h264" | "hevc";
  width: number;
  height: number;
  duration_sec: number;
  crf: number | null;
  crf_equivalent: number | null;
  passes: number;
  metric: "vmaf" | "ssim" | null;
  quality_mean: number | null;
  quality_low: number | null;
  quality_low_at_sec: number | null;
  words: string | null;
  encode_minutes: number | null;
  samples: { at_sec: number; weight: number; bps: number; quality: number }[];
  suggest_height: number | null;
  suggest_quality?: number | null;
  quality_low_video?: string | null;
  footage?: { height: number; seconds: number } | null;
  audio?: { codec: string; bps: number; channels: number; sample_rate: number };
  estimate_sec?: number;
  notes: string[];
}

export interface ExportFile {
  file: string;
  path: string;
  exists: boolean;
  size: number | null;
  created: string | null;
  project: string | null;
}

export interface Library {
  output_dir: string | null;
  projects?: ProjectSummary[];
  exports?: ExportFile[];
  scene_exports?: SceneExport[];
  sources: Source[];
  unknown: Output[];
  recent_output_dirs: string[];
  audio_cache_bytes?: number;
}

export type JobState = "queued" | "running" | "done" | "failed" | "cancelled" | "lost";

export interface JobCheckpoint {
  revamp_id: string;
  source_id: string;
  completed_blocks: number;
  total_blocks: number;
  completed_sec: number;
  total_sec: number;
  restored_path: string;
  preview_rev: number;
}

export interface Job {
  id: string;
  type: string;
  title: string;
  argv?: string[];
  display: string | null;
  output_dir: string;
  state: JobState;
  created: string;
  started: string | null;
  finished: string | null;
  returncode: number | null;
  step: { index: number; total: number; title: string } | null;
  progress: { prefix: string; processed_sec: number; total_sec: number | null; speed: string | null; eta_sec: number | null } | null;
  checkpoint?: JobCheckpoint | null;
  candidates: { window: string; done: number; total: number } | null;
  windows_done: string[];
  messages: { level: string; text: string }[];
  result: { output: string; sidecar: string | null; replaced: boolean; results: any } | null;
  error: string | null;
  meta: Record<string, any>;
  cancel_requested?: boolean;
}

export interface CliOption {
  dest: string;
  flag: string;
  kind: "flag" | "choice" | "value";
  default: any;
  choices: string[] | null;
  help: string | null;
  group: string | null;
  autotuned: boolean;
}

export interface FsList {
  dir: string;
  parent: string | null;
  entries: { name: string; path: string; is_dir: boolean; size: number | null }[];
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function call<T>(method: string, url: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method,
    headers: { "x-vac": "1", ...(body !== undefined ? { "content-type": "application/json" } : {}) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    let message = res.statusText;
    try {
      const data = await res.json();
      message = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail ?? data);
    } catch {
      message = (await res.text().catch(() => "")) || message;
    }
    throw new ApiError(res.status, message);
  }
  const type = res.headers.get("content-type") || "";
  return (type.includes("application/json") ? res.json() : res.text()) as Promise<T>;
}

const q = (params: Record<string, string | number | null | undefined>) =>
  new URLSearchParams(
    Object.entries(params)
      .filter(([, v]) => v !== null && v !== undefined && v !== "")
      .map(([k, v]) => [k, String(v)]),
  ).toString();

export const api = {
  candidateSettings: (plan: string, window: string, index: number) =>
    call<CandidateSettings>("GET", `/api/plans/candidate_settings?${q({ plan, window, index: String(index) })}`),
  subtitles: (sourceId: string) => call<SubtitleDoc>("GET", `/api/subtitles/${encodeURIComponent(sourceId)}`),
  editSubtitles: (sourceId: string, ops: SubtitleOp[]) =>
    call<{ rev: number; cues: Cue[]; removed: string[]; coverage: [number, number][] }>("POST", `/api/subtitles/${encodeURIComponent(sourceId)}/edit`, { ops }),
  subtitlesSetup: (fresh = false) => call<SubtitlesSetup>("GET", `/api/subtitles/setup${fresh ? "?fresh=true" : ""}`),
  glossary: () => call<{ he: string; en: string }[]>("GET", "/api/subtitles/glossary"),
  saveGlossary: (items: { he: string; en: string }[]) => call<{ he: string; en: string }[]>("PUT", "/api/subtitles/glossary", items),
  projectLevels: (name: string, video: unknown[]) =>
    call<Record<string, { lufs: number | null; gain_db: number }>>("POST", `/api/projects/${encodeURIComponent(name)}/levels`, { video }),
  projectSubtitles: (name: string) =>
    call<{ completeness: Record<"mixed" | "en" | "he", SubtitleCompleteness> }>("GET", `/api/projects/${encodeURIComponent(name)}/subtitles?lang=all`),
  appInfo: () => call<{ native: boolean; version: string }>("GET", "/api/app"),
  memory: () => call<{ used: number | null; budget: number | null; total: number | null; machine_used: number | null }>("GET", "/api/memory"),
  pick: (kind: "file" | "dir" | "audio", start?: string, multiple = false) =>
    call<{ path: string | null; paths: string[] }>("GET", `/api/fs/pick?${q({ kind, start, multiple: multiple ? "true" : null })}`),
  library: () => call<Library>("GET", "/api/library"),
  rescan: () => call<Library>("POST", "/api/library/rescan"),
  openProject: (output_dir: string) => call<Library>("POST", "/api/library/open", { output_dir }),
  probe: (id: string) => call<Probe>("GET", `/api/sources/${id}/probe`),
  addSource: (path: string) => call<Source>("POST", "/api/sources", { path }),
  /** Several videos at once: files, and/or every video directly inside a folder. */
  addSources: (sel: { paths?: string[]; folder?: string }) =>
    call<{ added: Source[]; missing: string[] }>("POST", "/api/sources/many", sel),
  fsList: (dir: string) => call<FsList>("GET", `/api/fs/list?${q({ dir })}`),
  reveal: (path: string) => call("POST", "/api/reveal", { path }),
  renameOutput: (name: string, tag: string) =>
    call<{ file: string; path: string; projects: string[] }>("POST", `/api/outputs/${encodeURIComponent(name)}/rename`, { tag }),
  deleteOutput: (name: string) => call<{ moved: string[]; projects: string[] }>("POST", `/api/outputs/${encodeURIComponent(name)}/delete`),
  outputUsedBy: (name: string) => call<{ used_by: { project: string; clips: number }[] }>("GET", `/api/outputs/${encodeURIComponent(name)}/used-by`),
  storage: (project?: string | null) => call<StorageUsage>("GET", `/api/storage${project ? `?${q({ project })}` : ""}`),
  discardCheckpoints: (project?: string | null) =>
    call<{ freed: number; cleaned: number }>("POST", `/api/storage/discard-checkpoints${project ? `?${q({ project })}` : ""}`),
  emptyTrash: () => call<{ freed: number }>("POST", "/api/trash/empty"),
  previewName: (source_id: string, start_sec: number, duration_sec: number | null, tag: string | null) =>
    call<{ name: string; exists: boolean }>("GET", `/api/outputs/preview-name?${q({ source_id, start_sec, duration_sec, tag })}`),
  setPick: (plan_path: string, window: string, index: number | null) =>
    call<PlanWindow>("POST", "/api/plans/pick", { plan_path, window, index }),
  deleteTuning: (plan_path: string, window: string) =>
    call<{ ok: boolean; trash: string }>("POST", "/api/plans/window/delete", { plan_path, window }),
  deleteCandidates: (plan_path: string, window: string) =>
    call("POST", "/api/plans/candidates/delete", { plan_path, window }),
  cliSchema: () => call<CliOption[]>("GET", "/api/cli/schema"),
  projects: () => call<ProjectSummary[]>("GET", "/api/projects"),
  createProject: (name: string) => call<any>("POST", "/api/projects", { name }),
  getProject: (name: string) => call<any>("GET", `/api/projects/${encodeURIComponent(name)}`),
  saveProject: (name: string, project: object) =>
    call<{ modified: string; rev: number }>("PUT", `/api/projects/${encodeURIComponent(name)}`, project),
  deleteProject: (name: string) => call("DELETE", `/api/projects/${encodeURIComponent(name)}`),
  addMusic: (name: string, path: string) =>
    call<{ path: string; duration_sec: number | null }>("POST", `/api/projects/${encodeURIComponent(name)}/music`, { path }),
  exportPlan: (name: string) => call<ExportPlan>("GET", `/api/projects/${encodeURIComponent(name)}/plan`),
  exportEstimate: (name: string) =>
    call<{ estimate: SizeEstimate | null; stale: boolean }>("GET", `/api/projects/${encodeURIComponent(name)}/estimate`),
  thumbs: (source: string) => call<{ interval: number; count: number }>("GET", `/media/thumbs?${q({ source })}`),
  sourceScenes: (id: string) => call<SourceScenes>("GET", `/api/sources/${encodeURIComponent(id)}/scenes`),
  jobs: () => call<Job[]>("GET", "/api/jobs"),
  job: (id: string) => call<Job>("GET", `/api/jobs/${id}`),
  jobLog: (id: string) => call<string>("GET", `/api/jobs/${id}/log`),
  preview: (req: object) => call<{ argv: string[]; display: string }>("POST", "/api/jobs/preview", req),
  submit: (req: object) => call<Job>("POST", "/api/jobs", req),
  cancel: (id: string) => call<Job>("DELETE", `/api/jobs/${id}`),
  retry: (id: string) => call<Job>("POST", `/api/jobs/${id}/retry`),
  removeJob: (id: string) => call<{ removed: string }>("POST", `/api/jobs/${id}/remove`),
  clearJobs: () => call<{ removed: string[] }>("POST", "/api/jobs/clear"),
  revampEstimate: (
    source_id: string,
    start_sec: number,
    duration_sec: number,
    preset: "hq" | "fast" = "hq",
    block_sec = 10,
    include_faces = false,
  ) =>
    call<RevampEstimate>(
      "GET",
      `/api/video-revamp/estimate?${q({ source_id, start_sec, duration_sec, preset, block_sec, include_faces: include_faces ? "true" : "false" })}`,
    ),
  faceAnalysis: (analysis_id: string) =>
    call<FaceAnalysisReview>("GET", `/api/faces/analysis/${encodeURIComponent(analysis_id)}`),
  revamp: (id: string) => call<VideoRevamp>("GET", `/api/video-revamp/${encodeURIComponent(id)}`),
  deleteRevamp: (id: string) => call<{ ok: boolean; trash: string }>("DELETE", `/api/video-revamp/${encodeURIComponent(id)}`),
  sceneExportEstimate: (params: {
    source_id: string;
    start_sec: number;
    end_sec: number;
    preset?: "whatsapp" | "balanced" | "high";
    codec?: "h264" | "hevc";
    max_mb?: number | null;
    revamp_id?: string | null;
    cleaned_output?: string | null;
  }) => call<SceneExportEstimate>("GET", `/api/scene-export/estimate?${q(params as any)}`),
  deleteSceneExport: (id: string) => call<{ ok: boolean; deleted: string }>("DELETE", `/api/scene-export/${encodeURIComponent(id)}`),
};

export const media = {
  file: (path: string) => `/media/file?${q({ path })}`,
  /** A frame of a source at `t` seconds (the server keeps it to 0.1 s). */
  frame: (source: string, t: number, w: 160 | 320 | 960 = 160) => `/media/frame?${q({ source, t: Math.round(t * 10) / 10, w })}`,
  /** An output's sound; with a duration, only that stretch (seconds into the output). */
  outputAudio: (file: string, start?: number, duration?: number) =>
    `/media/audio?${q({ kind: "output", file, start, duration })}`,
  /** The original sound under an output's window; with a duration, only that stretch. */
  originalFor: (file: string, start?: number, duration?: number) =>
    `/media/audio?${q({ kind: "original_for", file, start, duration })}`,
  original: (source: string, start: number, duration: number | null) =>
    `/media/audio?${q({ kind: "original", source, start, duration })}`,
};

export async function fetchArrayBuffer(url: string): Promise<ArrayBuffer> {
  const res = await fetch(url);
  if (!res.ok) {
    let message = res.statusText;
    try {
      message = (await res.json()).detail ?? message;
    } catch {
      /* not JSON */
    }
    throw new ApiError(res.status, message);
  }
  return res.arrayBuffer();
}
