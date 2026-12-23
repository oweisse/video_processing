"""An output folder seen as a project: its outputs, their sources and tuning plans.

Everything is read from files the CLIs write (the .params.json sidecars and
_tuning/*/plan.json), so the CLI and the GUI always see the same project. The
GUI's own files live in OUTPUT_DIR/_gui/.
"""
import hashlib
import json
import os
import re
import threading
import unicodedata
from pathlib import Path

from .. import probe as probe_mod
from ..events import clean as json_safe
from ..timeparse import format_time_filename

MEDIA_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".wav"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mts", ".m2ts"}
def is_video(path):
    """A file the library may serve as a source: a known video extension, else one ffprobe
    finds a picture in (tapes come as .mpg, .vob, .dv…). Anything else is refused, so
    /media/file never serves a document someone registered."""
    if Path(path).suffix.lower() in VIDEO_EXTENSIONS:
        return True
    from .. import probe
    try:
        info = probe.probe(str(path))
        # a still picture probes as one frame: not a video
        return bool(info.get("video")) and float(info.get("duration_sec") or 0) >= 0.5
    except Exception:
        return False


_WINDOW = re.compile(r"((?:\d+h)?\d+m\d+s)-((?:\d+h)?\d+m\d+s|end)", re.I)


def gui_dir(output_dir):
    return Path(output_dir) / "_gui"


def _load_json(path):
    """Parsed JSON with NaN/inf (which the CLIs' json.dumps writes) turned into null."""
    try:
        return json_safe(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def path_id(path):
    """Source id; falls back to the path alone when the file is gone."""
    try:
        return probe_mod.source_id(path)
    except OSError:
        return hashlib.sha1(os.path.abspath(path).encode()).hexdigest()[:12]


def name_parts(name, source_stem=None):
    """(window label, tag) written in an output's name."""
    stem = os.path.splitext(name)[0]
    matches = list(_WINDOW.finditer(stem))
    if not matches:
        return None, None
    m = matches[-1]
    rest = stem[m.end():]
    tag = rest[1:] if rest.startswith("_") and len(rest) > 1 else None
    return m.group(0), tag


def _label(window):
    start = window.get("requested_start_sec") or 0.0
    duration = window.get("requested_duration_sec")
    if duration is None:
        duration = window.get("actual_duration_sec")
        if duration is not None:
            duration -= window.get("keyframe_snap_sec") or 0.0
    end = None if duration is None else start + duration
    return f"{format_time_filename(start)}-{format_time_filename(end)}"


def _output_from_sidecar(output_dir, sidecar_path, record):
    params = record.get("parameters") or {}
    name = record.get("output") or Path(sidecar_path).name.replace(".params.json", ".mp4")
    path = Path(output_dir) / name
    window = record.get("window") or {}
    label, tag = name_parts(name)
    kind = "video"
    if params.get("compare") is not None:
        kind = "compare"
    elif params.get("filter_audio_only") or name.lower().endswith(".wav"):
        kind = "audio"
    try:
        size = path.stat().st_size
    except OSError:
        size = None
    return {
        "file": name,
        "path": str(path),
        "exists": size is not None,
        "sidecar": str(sidecar_path),
        "created": record.get("created"),
        "window": window,
        "label": label or _label(window),
        "tag": tag,
        "params": params,
        "results": record.get("results") or {},
        "reproduce": record.get("reproduce"),
        "size": size,
        "kind": kind,
        "source_path": params.get("input_video"),
    }


def _plan_summary(plan_path, plan):
    grid = plan.get("grid") or {}
    return {
        "path": str(plan_path),
        "dir": str(Path(plan_path).parent),
        "source_path": plan.get("source"),
        "separate_music": bool(grid.get("separate_music")),
        "source_kind": grid.get("source", "tape"),
        "method": plan.get("method"),
        "criteria": plan.get("criteria"),
        "windows": plan.get("windows", []),
    }


def _face_grade(mean_likeness: float, mean_delta_gain: float, coverage_pct: float) -> str:
    """Letter grade combining likeness to still photos, improvement over base, and frame coverage."""
    gain_pts = min(100.0, max(0.0, (mean_delta_gain + 0.05) * 250.0))
    q = 0.65 * mean_likeness + 0.20 * gain_pts + 0.15 * coverage_pct
    if q >= 90.0 and mean_likeness >= 88.0:
        return "A+"
    if q >= 82.0 and mean_likeness >= 80.0:
        return "A"
    if q >= 75.0 and mean_likeness >= 74.0:
        return "B+"
    if q >= 66.0:
        return "B"
    if q >= 55.0:
        return "C"
    return "D"


def _enrich_face_attribution(run_dir: Path, attribution: list[dict]) -> list[dict]:
    """Attach frame-weighted per-person improvement & change grades from likeness_report.json when available."""
    if not attribution:
        return []
    if all("grade" in a and "mean_delta_gain" in a for a in attribution):
        return attribution
    report = _load_json(run_dir / "likeness_report.json")
    if not isinstance(report, dict):
        report = _load_json(run_dir / "faces_stage5" / "likeness_report.json")
    per_track = (report or {}).get("per_track") if isinstance(report, dict) else None
    if not isinstance(per_track, list) or not per_track:
        return attribution

    # Group tracks by display_name (covers merged clusters) and by person_id
    by_name: dict[str, list[dict]] = {}
    by_pid: dict[str, list[dict]] = {}
    for tr in per_track:
        if not isinstance(tr, dict):
            continue
        dn = str(tr.get("display_name") or "").strip()
        pid = str(tr.get("person_id") or "").strip()
        if dn:
            by_name.setdefault(dn, []).append(tr)
        if pid:
            by_pid.setdefault(pid, []).append(tr)

    out = []
    for item in attribution:
        dn = str(item.get("display_name") or "").strip()
        pid = str(item.get("person_id") or "").strip()
        trs = by_name.get(dn) or by_pid.get(pid) or []
        if not trs:
            out.append(item)
            continue
        tot_f = sum(int(t.get("num_frames") or 0) for t in trs)
        acc_f = sum(int(t.get("accepted_frames") or 0) for t in trs)
        w_sum = max(1, tot_f)
        mean_lk = sum(float(t.get("mean_likeness") or 0.0) * int(t.get("num_frames") or 0) for t in trs) / w_sum
        mean_gain = sum(float(t.get("mean_delta_gain") or 0.0) * int(t.get("num_frames") or 0) for t in trs) / w_sum
        mean_scan = sum(float(t.get("mean_s_scan") or 1.0) * int(t.get("num_frames") or 0) for t in trs) / w_sum
        cov_pct = round(100.0 * acc_f / w_sum, 1)
        change_pct = round(max(0.0, min(100.0, (1.0 - mean_scan) * 100.0)), 1)
        out.append({
            **item,
            "total_frames": tot_f,
            "accepted_frames": acc_f,
            "coverage_pct": cov_pct,
            "mean_likeness": round(mean_lk, 1),
            "mean_delta_gain": round(mean_gain, 4),
            "change_pct": change_pct,
            "grade": _face_grade(mean_lk, mean_gain, cov_pct),
        })
    return out


def scan(output_dir, extra_sources=()):
    """The project in output_dir as a JSON-ready dict (see docs/gui-design.md §5.1)."""
    output_dir = Path(output_dir)
    sources = {}

    def source_for(path):
        # macOS hands out decomposed (NFD) Hebrew/accented names in some places and
        # composed ones in others; one source must not show up twice.
        path = unicodedata.normalize("NFC", os.path.abspath(path))
        if path not in sources:
            exists = os.path.exists(path)
            sources[path] = {"id": path_id(path), "path": path, "name": Path(path).name,
                             "exists": exists, "outputs": [], "plans": [], "revamps": [],
                             "scene_exports": []}
        return sources[path]

    with_sidecar = set()
    unknown = []
    exports = []
    for sidecar in sorted(output_dir.glob("*.params.json")):
        record = _load_json(sidecar)
        if not isinstance(record, dict):
            continue
        if record.get("kind") == "export":       # an edit's export: listed with its project
            name = record.get("output") or ""
            with_sidecar.add(name)
            path = output_dir / name
            exists = bool(name) and path.is_file()
            exports.append({"file": name, "path": str(path), "exists": exists,
                            "size": path.stat().st_size if exists else None,
                            "created": record.get("created"),
                            "project": (record.get("project") or {}).get("name")
                            or Path(record.get("project_path") or "").parent.name or None})
            continue
        out = _output_from_sidecar(output_dir, sidecar, record)
        with_sidecar.add(out["file"])
        if out["source_path"]:
            source_for(out["source_path"])["outputs"].append(out)
        else:
            unknown.append(out)
    for path in sorted(output_dir.iterdir()) if output_dir.is_dir() else []:
        if (path.is_file() and path.suffix.lower() in MEDIA_EXTENSIONS
                and path.name not in with_sidecar and not path.name.endswith(".partial")):
            label, tag = name_parts(path.name)
            unknown.append({"file": path.name, "path": str(path), "exists": True,
                            "sidecar": None, "created": None, "window": None,
                            "label": label, "tag": tag, "params": {}, "results": {},
                            "reproduce": None, "size": path.stat().st_size,
                            "kind": "audio" if path.suffix.lower() == ".wav" else "video",
                            "source_path": None})

    for plan_path in sorted((output_dir / "_tuning").glob("*/plan.json")):
        plan = _load_json(plan_path)
        if isinstance(plan, dict) and plan.get("source"):
            source_for(plan["source"])["plans"].append(_plan_summary(plan_path, plan))
    for manifest_path in sorted((output_dir / "_video_revamp").glob("*/manifest.json")):
        rec = _load_json(manifest_path)
        if not isinstance(rec, dict) or not rec.get("source_path"):
            continue
        restored = Path(rec.get("restored_path") or "")
        if not restored.is_file():
            continue
        ba = Path(rec.get("before_after_path") or "")
        run_dir = manifest_path.parent
        status = rec.get("status") or "complete"
        resumable = (
            status in ("partial", "in_progress")
            and bool(rec.get("resumable", True))
            and (run_dir / "checkpoint.json").is_file()
            and (run_dir / "s1" / "clean_1x.mov").is_file()
        )
        item = {
            **rec,
            "status": status,
            "resumable": resumable,
            "preview_rev": int(rec.get("preview_rev") or rec.get("completed_blocks") or 0),
            "anchored_faces": bool(rec.get("anchored_faces", False)),
            "base_revamp_id": rec.get("base_revamp_id"),
            "stills_dir": rec.get("stills_dir"),
            "attribution": _enrich_face_attribution(run_dir, rec.get("attribution") or []),
            "requested_duration_sec": rec.get("requested_duration_sec") or rec.get("duration_sec"),
            "requested_end_sec": rec.get("requested_end_sec") or rec.get("end_sec"),
            "block_sec": rec.get("block_sec") or 10.0,
            "manifest": str(manifest_path),
            "dir": str(run_dir),
            "exists": True,
            "has_before_after": ba.is_file(),
            "before_after_mtime": int(ba.stat().st_mtime) if ba.is_file() else 0,
        }
        source_for(rec["source_path"])["revamps"].append(item)
    scene_exports = []
    scenes_dir = output_dir / "scenes"
    if scenes_dir.is_dir():
        for sc_path in sorted(scenes_dir.glob("*.scene.json")):
            rec = _load_json(sc_path)
            if not isinstance(rec, dict) or not rec.get("file"):
                continue
            mp4 = Path(rec.get("path") or (scenes_dir / rec["file"]))
            if not mp4.is_file():
                continue
            entry = {
                **rec,
                "path": str(mp4),
                "sidecar": str(sc_path),
                "size": mp4.stat().st_size,
                "exists": True,
            }
            scene_exports.append(entry)
            if rec.get("source_path"):
                source_for(rec["source_path"])["scene_exports"].append(entry)
    for path in extra_sources:
        source_for(path)

    for s in sources.values():
        s["outputs"].sort(key=lambda o: (o["window"] or {}).get("actual_start_sec") or 0)
        s["revamps"].sort(key=lambda r: r.get("created") or "", reverse=True)
        s["scene_exports"].sort(key=lambda r: r.get("created") or "", reverse=True)
        kinds = [p["source_kind"] for p in s["plans"]]
        kinds += [o["params"].get("source") for o in s["outputs"] if o["params"].get("source")]
        s["source_kind"] = kinds[-1] if kinds else None
        s["probe"] = cached_probe(output_dir, s)
        s["prep"] = prep_state(output_dir, s["id"])
        s["scenes"] = scenes_state(output_dir, s["id"])
        s["subtitles"] = subtitles_state(output_dir, s["id"])
    ordered = sorted(sources.values(), key=lambda s: s["name"].lower())
    from . import projects
    return {"output_dir": str(output_dir), "sources": ordered,
            "unknown": sorted(unknown, key=lambda o: o["file"]),
            "exports": sorted(exports, key=lambda o: o["created"] or "", reverse=True),
            "scene_exports": sorted(scene_exports, key=lambda o: o.get("created") or "", reverse=True),
            "projects": projects.list_projects(output_dir)}


def subtitles_state(output_dir, source_id):
    """A small summary of a source's subtitles (docs/subtitles-plan.md §6.2), or None."""
    from .. import subs
    path = subs.doc_path(output_dir, source_id)
    if not path.is_file():
        return None
    try:
        return subs.summary(subs.load(path))
    except (OSError, ValueError):
        return None


def prep_cache(output_dir):
    return gui_dir(output_dir) / "cache"


def prep_state(output_dir, source_id):
    """Which editing aids (proxy, thumbnails, waveform) exist for a source."""
    from ..prep import targets
    t = targets(prep_cache(output_dir), source_id)
    return {"proxy": t["proxy"].is_file(), "thumbs": (t["thumbs"] / "interval.txt").is_file(),
            "peaks": t["peaks"].is_file()}


def scenes_state(output_dir, source_id):
    """Summary of cached scene-change detection for a source, or None if not scanned yet."""
    from ..prep import targets
    from ..scenes import read_scenes_file
    data = read_scenes_file(targets(prep_cache(output_dir), source_id)["scenes"])
    if data is None:
        return None
    return {"ready": True, "count": len(data.get("cuts") or [])}


def _probe_cache(output_dir, source_id):
    return gui_dir(output_dir) / "cache" / "probe" / f"{source_id}.json"


def cached_probe(output_dir, source):
    """The cached probe, unless it is missing or older than the probe's current version."""
    data = _load_json(_probe_cache(output_dir, source["id"]))
    if not isinstance(data, dict) or (data.get("probe_version") or 1) < probe_mod.PROBE_VERSION:
        return None
    return data


def probe_source(output_dir, source):
    """ffprobe the source once; the result is cached per source id."""
    cached = cached_probe(output_dir, source)
    if cached:
        return cached
    data = probe_mod.probe(source["path"])
    path = _probe_cache(output_dir, source["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data


class Library:
    """The open project, rescanned on demand; thread-safe."""

    def __init__(self, output_dir):
        self._lock = threading.Lock()
        self.output_dir = Path(os.path.abspath(os.path.expanduser(output_dir)))
        self._data = None

    @property
    def gui_dir(self):
        return gui_dir(self.output_dir)

    def _extra_sources_path(self):
        return self.gui_dir / "sources.json"

    def extra_sources(self):
        data = _load_json(self._extra_sources_path())
        return [p for p in data if isinstance(p, str)] if isinstance(data, list) else []

    def add_source(self, path):
        return self.add_sources([path])["added"][0]

    def add_sources(self, paths=(), folder=None):
        """Add videos as sources: files, and/or every video directly inside a folder.
        Returns {"added": [sources], "missing": [paths]}; raises FileNotFoundError when
        none of them exists."""
        paths = [os.path.abspath(os.path.expanduser(p)) for p in paths]
        if folder:
            folder = os.path.abspath(os.path.expanduser(folder))
            if not os.path.isdir(folder):
                raise FileNotFoundError(folder)
            paths += sorted(str(p) for p in Path(folder).iterdir()
                            if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
                            and not p.name.startswith(".") and ".partial" not in p.name)
        found = [p for p in dict.fromkeys(paths) if os.path.isfile(p) and is_video(p)]
        missing = [p for p in paths if p not in found]
        if not found:
            raise FileNotFoundError(missing[0] if missing else (folder or ""))
        extra = self.extra_sources()
        new = [p for p in found if p not in extra]
        if new:
            self.gui_dir.mkdir(parents=True, exist_ok=True)
            self._extra_sources_path().write_text(json.dumps(extra + new, indent=2,
                                                             ensure_ascii=False),
                                                  encoding="utf-8")
        self.rescan()
        return {"added": [self.source_by_path(p) for p in found], "missing": missing}

    def get(self):
        with self._lock:
            if self._data is None:
                self._data = scan(self.output_dir, self.extra_sources())
            return self._data

    def rescan(self):
        with self._lock:
            self._data = None
        return self.get()

    def source(self, source_id):
        return next((s for s in self.get()["sources"] if s["id"] == source_id), None)

    def source_by_path(self, path):
        path = unicodedata.normalize("NFC", os.path.abspath(path))
        return next((s for s in self.get()["sources"] if s["path"] == path), None)

    def output(self, name):
        data = self.get()
        for s in data["sources"]:
            for o in s["outputs"]:
                if o["file"] == name:
                    return o
        return next((o for o in data["unknown"] if o["file"] == name), None)

    def plan(self, plan_path):
        plan_path = os.path.abspath(plan_path)
        for s in self.get()["sources"]:
            for p in s["plans"]:
                if p["path"] == plan_path:
                    return p
        return None

    def revamp(self, revamp_id):
        for s in self.get()["sources"]:
            for r in s.get("revamps") or []:
                if r.get("id") == revamp_id:
                    return r
        return None

    def scene_export(self, scene_id):
        for se in self.get().get("scene_exports") or []:
            if se.get("id") == scene_id:
                return se
        return None

    def allowed(self, path):
        """Files the media endpoint may serve: inside the project, or a known source."""
        real = os.path.realpath(path)
        root = os.path.realpath(self.output_dir)
        if real == root or real.startswith(root + os.sep):
            return True
        return any(os.path.realpath(s["path"]) == real for s in self.get()["sources"])
