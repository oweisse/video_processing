"""How much disk each video takes, and what the editor added on top of it.

Per video: the original file; the editing copies (light proxy, thumbnails, sound peaks,
cached frames and posters); the tuning audio (each tuning run's kept candidate audio and
listening files); the rendered versions (cleaned videos and their .params.json);
revamped HD videos (FlashVSR restored + side-by-side); saved revamp checkpoints
(Stage 1 frames + block checkpoints for resuming partial runs); and subtitles. Per
project: those of its videos plus its own folder (copied music, the project file) and the
exported video. And what waits in the library's _trash.
"""
import json
import os
import shutil
import unicodedata
from pathlib import Path

from .. import prep
from . import library as library_mod, projects


def du(path):
    """Bytes a file or folder takes (0 if it is missing)."""
    path = Path(path)
    try:
        if path.is_file():
            return path.stat().st_size
    except OSError:
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _prefixed(folder, prefix):
    folder = Path(folder)
    if not folder.is_dir():
        return 0
    total = 0
    with os.scandir(folder) as it:
        for e in it:
            if e.name.startswith(prefix):
                try:
                    total += e.stat().st_size
                except OSError:
                    pass
    return total


def _norm_path(p):
    return unicodedata.normalize("NFC", os.path.abspath(str(p))) if p else ""


def _checkpoint_paths(run_dir: Path) -> list[Path]:
    return [
        run_dir / "blocks",
        run_dir / "s1" / "clean_1x.mov",
        run_dir / "s1" / "clean.mov",
        run_dir / "s1" / "clean_preview.mp4",
        run_dir / "stabilization_matrices.npy",
        run_dir / "checkpoint.json",
        run_dir / "plan.json",
        run_dir / "restored_video_only.mp4",
        run_dir / "orig_audio.m4a",
        run_dir / "preview_video_only.mp4",
        run_dir / "preview_audio.m4a",
    ]


def _checkpoint_bytes(run_dir: Path) -> int:
    return sum(du(p) for p in _checkpoint_paths(run_dir))


def _load_json_safe(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _scan_orphan_revamps(output_dir: Path, known_dirs: set[str]):
    """Find `_video_revamp/*` dirs without a valid manifest/restored.mp4 (crashed or in-progress)."""
    root = output_dir / "_video_revamp"
    if not root.is_dir():
        return [], 0
    by_source = {}
    unmatched = 0
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or str(entry.resolve()) in known_dirs:
            continue
        size = du(entry)
        if size <= 0:
            continue
        rec = _load_json_safe(entry / "manifest.json") or _load_json_safe(entry / "s1" / "timeline.json")
        src_path = _norm_path((rec or {}).get("source_path"))
        if src_path:
            by_source.setdefault(src_path, []).append((entry, size))
        else:
            unmatched += size
    return by_source, unmatched


def source_usage(output_dir, source, orphan_map=None):
    """Bytes per category for one library video."""
    output_dir = Path(output_dir)
    cache = library_mod.prep_cache(output_dir)
    t = prep.targets(cache, source["id"])
    sid = source["id"]
    editing = (du(t["proxy"]) + du(t["thumbs"]) + du(t["peaks"]) + du(t["scenes"])
               + _prefixed(output_dir / "_gui" / "cache" / "frames", f"{sid}_")
               + _prefixed(output_dir / "_gui" / "cache" / "posters", f"{sid}_"))
    tuning = sum(du(d) for d in {p["dir"] for p in source.get("plans") or []})
    rendered = 0
    for o in source.get("outputs") or []:
        rendered += du(o["path"]) + (du(o["sidecar"]) if o.get("sidecar") else 0)

    revamped = 0
    checkpoints = 0
    checkpoint_runs = 0
    for r in source.get("revamps") or []:
        rdir = Path(r["dir"]) if r.get("dir") else Path(r["restored_path"]).parent
        total_dir = du(rdir)
        cp_bytes = _checkpoint_bytes(rdir)
        revamped += max(0, total_dir - cp_bytes)
        if cp_bytes > 0:
            checkpoints += cp_bytes
            checkpoint_runs += 1

    if orphan_map:
        for _entry, sz in orphan_map.get(_norm_path(source.get("path")), ()):
            checkpoints += sz
            checkpoint_runs += 1

    try:
        original = os.stat(source["path"]).st_size
    except OSError:
        original = (source.get("probe") or {}).get("size") or 0
    subtitles = du(output_dir / "_subtitles" / sid)
    return {
        "original": original,
        "editing": editing,
        "tuning": tuning,
        "rendered": rendered,
        "revamped": revamped,
        "checkpoints": checkpoints,
        "checkpoint_runs": checkpoint_runs,
        "subtitles": subtitles,
    }


def _project_sources(output_dir: Path, library: dict, project_name: str | None):
    sources = library["sources"]
    if not project_name:
        return sources
    project = projects.load(output_dir, project_name)
    ids = set((project.get("sources") or {}).keys())
    paths = {_norm_path(v.get("path")) for v in (project.get("sources") or {}).values()}
    return [s for s in sources if s["id"] in ids or _norm_path(s.get("path")) in paths]


def usage(output_dir, library, project_name=None):
    """Per-video usage (of one project's videos, or the whole library), with totals."""
    output_dir = Path(output_dir)
    sources = _project_sources(output_dir, library, project_name)
    project_files = exported = 0
    if project_name:
        project = projects.load(output_dir, project_name)
        folder = projects.path(output_dir, project_name).parent
        project_files = du(folder)
        from .. import export
        out = export.output_path(project, projects.path(output_dir, project_name))
        exported = du(out) if Path(out).parent != folder else 0   # inside the folder: counted already

    known_revamp_dirs = set()
    for s in library["sources"]:
        for r in s.get("revamps") or []:
            rdir = Path(r["dir"]) if r.get("dir") else Path(r["restored_path"]).parent
            known_revamp_dirs.add(str(rdir.resolve()))
    orphan_map, unmatched_orphans = _scan_orphan_revamps(output_dir, known_revamp_dirs)

    rows = []
    for s in sources:
        u = source_usage(output_dir, s, orphan_map=orphan_map)
        rows.append({
            "id": s["id"],
            "name": s["name"],
            "exists": s.get("exists", True),
            "versions": sum(1 for o in s.get("outputs") or [] if o.get("exists")),
            "tunings": sum(len(p.get("windows") or []) for p in s.get("plans") or []),
            "revamps": sum(1 for r in s.get("revamps") or [] if r.get("exists")),
            **u,
            "extra": u["editing"] + u["tuning"] + u["rendered"] + u["revamped"] + u["checkpoints"] + u["subtitles"],
        })
    totals = {
        k: sum(r[k] for r in rows)
        for k in ("original", "editing", "tuning", "rendered", "revamped", "checkpoints", "subtitles", "extra")
    }
    if not project_name and unmatched_orphans:
        totals["checkpoints"] += unmatched_orphans
        totals["extra"] += unmatched_orphans
    totals["project_files"] = project_files
    totals["exported"] = exported + du(output_dir / "scenes")
    return {
        "project": project_name,
        "videos": rows,
        "totals": totals,
        "trash": du(output_dir / "_trash"),
    }


def discard_checkpoints(output_dir, library, project_name=None, active_run_ids=()):
    """Delete saved revamp checkpoint intermediates while keeping playable partial MP4s intact.

    Skips any directory whose name is in `active_run_ids` (actively queued/running jobs).
    """
    output_dir = Path(output_dir)
    active = {str(x) for x in active_run_ids if x}
    sources = _project_sources(output_dir, library, project_name)
    source_paths = {_norm_path(s.get("path")) for s in sources}

    freed = 0
    cleaned = 0
    known_dirs = set()

    for s in sources:
        for r in s.get("revamps") or []:
            rdir = Path(r["dir"]) if r.get("dir") else Path(r["restored_path"]).parent
            known_dirs.add(str(rdir.resolve()))
            if rdir.name in active or r.get("id") in active:
                continue
            bytes_here = 0
            for p in _checkpoint_paths(rdir):
                sz = du(p)
                if sz <= 0:
                    continue
                try:
                    if p.is_dir():
                        shutil.rmtree(p)
                    else:
                        p.unlink(missing_ok=True)
                    bytes_here += sz
                except OSError:
                    pass
            if bytes_here > 0:
                freed += bytes_here
                cleaned += 1
                mpath = rdir / "manifest.json"
                rec = _load_json_safe(mpath)
                if rec is not None and rec.get("resumable"):
                    rec["resumable"] = False
                    tmp = mpath.with_name(mpath.name + ".tmp")
                    tmp.write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    os.replace(tmp, mpath)

    # Also clear orphaned crashed revamp dirs with no restored.mp4 (matching project or all if library-wide)
    root = output_dir / "_video_revamp"
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if not entry.is_dir() or str(entry.resolve()) in known_dirs or entry.name in active:
                continue
            if (entry / "restored.mp4").is_file() and (entry / "manifest.json").is_file():
                continue
            rec = _load_json_safe(entry / "manifest.json") or _load_json_safe(entry / "s1" / "timeline.json")
            src_path = _norm_path((rec or {}).get("source_path"))
            if project_name and src_path not in source_paths:
                continue
            sz = du(entry)
            if sz > 0:
                shutil.rmtree(entry, ignore_errors=True)
                freed += sz
                cleaned += 1

    return {"freed": freed, "cleaned": cleaned}
