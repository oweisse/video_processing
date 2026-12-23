"""Tests for single-scene shareable MP4 export, subtitle burn-in, library discovery, and API."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from video_audio_cleaner import probe as probe_mod
from video_audio_cleaner import scene_export, sub_burn, subs
from video_audio_cleaner.gui import commands, library as library_mod
from video_audio_cleaner.gui.app import create_app


def _make_test_media(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Generate a tiny 3-second synthetic video (1280x960 + tone), a 3s revamped video, and a 1.5s cleaned audio."""
    orig = tmp_path / "wedding.mp4"
    rev = tmp_path / "restored.mp4"
    clean = tmp_path / "cleaned_voice.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "color=c=0x223344:s=1280x960:d=3:r=25",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=3:sample_rate=48000",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        str(orig),
    ], check=True)
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "color=c=0x334455:s=1568x1280:d=3:r=25",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=3:sample_rate=48000",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        str(rev),
    ], check=True)
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "sine=frequency=880:duration=1.5:sample_rate=48000",
        "-c:a", "aac", "-b:a", "128k",
        str(clean),
    ], check=True)
    return orig, rev, clean


def test_scene_export_estimates_and_dimensions():
    assert scene_export.compute_target_size(1568, 1280, 1.0, 720) == (882, 720)
    assert scene_export.compute_target_size(1280, 720, 16 / 15, 720) == (1366, 720)
    assert scene_export.compute_target_size(1568, 1280, 1.0, None) == (1568, 1280)

    wa = scene_export.estimate_scene_export(120.0, src_w=1568, src_h=1280, preset="whatsapp")
    bal = scene_export.estimate_scene_export(120.0, src_w=1568, src_h=1280, preset="balanced")
    hq = scene_export.estimate_scene_export(120.0, src_w=1568, src_h=1280, preset="high")
    assert wa["height"] == 720
    assert bal["height"] == 1080
    assert hq["height"] == 1280
    assert wa["est_mb"] < bal["est_mb"] < hq["est_mb"]

    capped = scene_export.estimate_scene_export(120.0, src_w=1568, src_h=1280, preset="whatsapp", max_mb=16.0)
    assert capped["capped"] is True
    assert capped["est_mb"] <= 16.0


def test_scene_export_e2e_revamped_partial_clean_audio_and_burned_hebrew_subtitles(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("VAC_GUI_SETTINGS", str(tmp_path / "settings.json"))
    orig, rev, clean = _make_test_media(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    lib = library_mod.Library(out_dir)
    lib.gui_dir.mkdir(parents=True, exist_ok=True)
    (lib.gui_dir / "sources.json").write_text(json.dumps([str(orig)]), encoding="utf-8")
    sid = library_mod.path_id(str(orig))

    # Write a mixed Hebrew + English subtitle cue inside [0, 3]
    spath = subs.doc_path(out_dir, sid)
    spath.parent.mkdir(parents=True, exist_ok=True)
    doc = subs.empty(sid, str(orig), 3.0)
    doc["cues"].append({
        "id": "c1", "start": 0.4, "end": 2.4,
        "text": "הרי את מקודשת לי\nWith this ring",
        "lang": "mixed", "edited": False, "timed": False, "flags": [], "tr": {},
    })
    spath.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    # Export with revamped picture, partial cleaned audio (0.8..2.3s inside 0..3s), and burned-in subtitles
    sub_mode = "burn" if sub_burn.has_native_renderer() else "soft"
    sc = scene_export.export_scene(
        source_path=orig,
        output_dir=out_dir,
        source_id=sid,
        start_sec=0.0,
        end_sec=3.0,
        title="Chuppah Ring",
        preset="whatsapp",
        codec="h264",
        revamp_id="rev_1",
        video_path=rev,
        video_start_sec=0.0,
        picture_label="HD+Faces · High Quality",
        cleaned_audio_path=clean,
        cleaned_audio_start_sec=0.8,
        cleaned_audio_duration_sec=1.5,
        audio_label="Cleaned · O pick",
        subtitle_lang="mixed",
        subtitle_mode=sub_mode,
        normalize_audio=True,
        fade_sec=0.2,
    )

    out_mp4 = Path(sc["path"])
    assert out_mp4.is_file()
    assert out_mp4.parent == out_dir / "scenes"
    assert out_mp4.name == "Chuppah Ring.mp4"
    assert sc["width"] == 882 and sc["height"] == 720
    assert sc["cleaned_coverage_sec"] == 1.5
    assert sc["subtitle_cues"] == 1
    assert sc["subtitle_mode"] == sub_mode

    info = probe_mod.probe(str(out_mp4))
    assert info["video"]["width"] == 882 and info["video"]["height"] == 720
    assert info["video"]["codec"] == "h264"
    assert info["audio"] is not None
    assert 2.6 <= info["duration_sec"] <= 3.3

    # Verify Library discovery + API estimate/preview/delete
    data = lib.rescan()
    assert len(data["scene_exports"]) == 1
    assert len(data["sources"][0]["scene_exports"]) == 1
    assert lib.allowed(str(out_mp4)) is True

    app = create_app(output_dir=str(out_dir))
    with TestClient(app) as client:
        est = client.get(
            f"/api/scene-export/estimate?source_id={sid}&start_sec=0&end_sec=3&preset=whatsapp",
            headers={"x-vac": "1"},
        )
        assert est.status_code == 200
        ebody = est.json()
        assert ebody["subtitles"]["mixed"] == 1
        assert ebody["height"] == 720

        prev = client.post(
            "/api/jobs/preview",
            json={
                "type": "export_scene",
                "source_id": sid,
                "start_sec": 0.0,
                "end_sec": 3.0,
                "title": "Chuppah Ring",
                "preset": "whatsapp",
                "subtitle_lang": "mixed",
                "subtitle_mode": sub_mode,
            },
            headers={"x-vac": "1"},
        )
        assert prev.status_code == 200
        assert prev.json()["display"].startswith("export-scene ")

        dl = client.delete(f"/api/scene-export/{sc['id']}", headers={"x-vac": "1"})
        assert dl.status_code == 200
        assert not out_mp4.exists()
        assert client.get("/api/library", headers={"x-vac": "1"}).json()["scene_exports"] == []
        assert lib.rescan()["scene_exports"] == []
