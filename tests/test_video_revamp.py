"""Tests for FlashVSR v1.1 video revamp backend: estimation, library scan, API, and export."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from video_audio_cleaner import export as export_mod
from video_audio_cleaner.faces.revamp_checkpoint import (
    block_video_path,
    check_free_disk_space,
    contiguous_completed_prefix,
    load_checkpoint,
    plan_checkpoint_blocks,
    write_json_atomic,
)
from video_audio_cleaner.faces.revamp_estimate import estimate_revamp
from video_audio_cleaner.gui import commands, library as library_mod
from video_audio_cleaner.gui.app import create_app


def test_revamp_estimate_scales_with_duration_and_preset():
    hq = estimate_revamp(15.0, fps=30.0, preset="hq", source_kind="tape")
    fast = estimate_revamp(15.0, fps=30.0, preset="fast", source_kind="tape")
    assert hq["est_frames"] == 375
    assert fast["est_frames"] == 375
    assert hq["est_seconds"] > fast["est_seconds"]
    assert hq["memory_gb"] > fast["memory_gb"]
    assert "min" in hq["est_label"]


def test_revamp_commands_argv_and_display():
    argv = commands.revamp_video_argv(
        "/tmp/tape.mp4", "/tmp/out", "src123", 636.0, 15.0,
        preset="hq", stabilize=True, white_balance=True, tag="ring",
    )
    assert "-m" in argv and "video_audio_cleaner.faces.revamp_cli" in argv
    assert "--stabilize" in argv and "--white_balance" in argv and "--tag" in argv
    disp = commands.display(argv)
    assert disp.startswith("revamp-video ")
    assert "--progress" not in disp


def test_library_scan_discovers_video_revamps_and_api_estimate(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("VAC_GUI_SETTINGS", str(tmp_path / "settings.json"))
    src = tmp_path / "wedding.mp4"
    src.write_bytes(b"fake-video-bytes")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    # Register source in extra_sources & create a fake revamp manifest
    lib = library_mod.Library(out_dir)
    lib.gui_dir.mkdir(parents=True, exist_ok=True)
    (lib.gui_dir / "sources.json").write_text(json.dumps([str(src)]), encoding="utf-8")

    run_dir = out_dir / "_video_revamp" / "revamp_test_1"
    run_dir.mkdir(parents=True)
    restored = run_dir / "restored.mp4"
    ba = run_dir / "before_after.mp4"
    restored.write_bytes(b"restored")
    ba.write_bytes(b"ba")
    manifest = {
        "id": "revamp_test_1",
        "source_id": library_mod.path_id(str(src)),
        "source_path": str(src),
        "source_name": src.name,
        "start_sec": 636.0,
        "duration_sec": 15.0,
        "end_sec": 651.0,
        "fps": 25.0,
        "preset": "hq",
        "preset_label": "High Quality",
        "stabilize": True,
        "white_balance": True,
        "tag": "ring",
        "created": "2026-12-16T10:00:00+00:00",
        "restored_path": str(restored),
        "before_after_path": str(ba),
        "has_audio": True,
        "width": 1568,
        "height": 1216,
        "size": 8,
        "elapsed_sec": 680.0,
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    data = lib.rescan()
    assert len(data["sources"]) == 1
    revamps = data["sources"][0]["revamps"]
    assert len(revamps) == 1
    assert revamps[0]["id"] == "revamp_test_1"
    assert revamps[0]["has_before_after"] is True
    assert lib.allowed(str(restored)) is True
    assert lib.allowed(str(ba)) is True

    app = create_app(output_dir=str(out_dir))
    with TestClient(app) as client:
        sid = data["sources"][0]["id"]
        r = client.get(
            f"/api/video-revamp/estimate?source_id={sid}&start_sec=10&duration_sec=15&preset=hq",
            headers={"x-vac": "1"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["est_seconds"] > 60
        assert "presets" in body

        prev = client.post(
            "/api/jobs/preview",
            json={"type": "revamp_video", "source_id": sid, "start_sec": 10, "duration_sec": 15, "preset": "fast"},
            headers={"x-vac": "1"},
        )
        assert prev.status_code == 200
        assert "revamp-video" in prev.json()["display"]

        # Delete revamp moves it cleanly to _trash
        dl = client.delete("/api/video-revamp/revamp_test_1", headers={"x-vac": "1"})
        assert dl.status_code == 200
        assert not run_dir.exists()


def test_export_plan_and_video_graph_orthogonal_clip_video_and_audio(tmp_path: Path):
    src = tmp_path / "tape.mp4"
    rev = tmp_path / "restored.mp4"
    aud = tmp_path / "cleaned.mp4"
    for p in (src, rev, aud):
        p.write_bytes(b"0")

    project = {
        "schema": 1,
        "name": "test",
        "canvas": {"width": 1280, "height": 720, "fps": 25.0},
        "sources": {
            "s1": {
                "path": str(src),
                "probe": {"video": {"width": 1280, "height": 720, "fps": 25.0, "sar": 1.0, "field_order": "progressive"}},
            }
        },
        "tracks": {
            "video": [
                {
                    "id": "c1",
                    "source": "s1",
                    "in_sec": 638.0,
                    "out_sec": 648.0,
                    "audio": {"file": str(aud), "start_sec": 636.0, "duration_sec": 15.0},
                    "video": {"file": str(rev), "revamp_id": "r1", "start_sec": 636.0, "duration_sec": 15.0},
                }
            ],
            "music": [],
        },
    }

    pl = export_mod.plan(project, keyframe_at=lambda _p, t: t)
    assert pl["mode"] == "encode"
    assert any("revamped video" in r for r in pl["reasons"])

    inputs = export_mod.Inputs()
    vchains, used = export_mod.video_graph(project, inputs, project["canvas"])
    # Video input reads from restored.mp4 at offset 638 - 636 = 2.0s, and leaves `used` empty for orthogonal audio
    assert str(rev) in inputs.args
    assert "2.000000" in inputs.args
    assert 0 not in used
    achains, _ = export_mod.audio_graph(project, inputs, video_inputs=used)
    assert str(aud) in inputs.args
    assert len(vchains) >= 2 and len(achains) >= 1


def test_plan_checkpoint_blocks_scene_aware_and_intra_scene_preroll():
    # Scene 0: 150 frames (6s, fits in 1 block); Scene 1: 750 frames (30s -> 3 blocks of 250f at 10s target)
    scene_ids = [0] * 150 + [1] * 750
    blocks = plan_checkpoint_blocks(scene_ids, fps=25.0, block_sec=10.0)
    assert len(blocks) == 4
    # Exact contiguous non-overlapping ownership of all 900 frames
    assert blocks[0].start_frame == 0 and blocks[-1].end_frame == 900
    for a, b in zip(blocks, blocks[1:]):
        assert a.end_frame == b.start_frame
    # Scene 0 (single block) has zero preroll / overlap
    assert blocks[0].preroll == 0 and blocks[0].crossfade_in == 0 and blocks[0].tail_overlap == 0
    # Scene 1 block 0 starts at scene cut -> preroll=0, tail_overlap=4
    assert blocks[1].preroll == 0 and blocks[1].crossfade_in == 0 and blocks[1].tail_overlap == 4
    # Scene 1 middle block -> preroll=32, crossfade_in=4, tail_overlap=4
    assert blocks[2].preroll == 32 and blocks[2].crossfade_in == 4 and blocks[2].tail_overlap == 4
    assert blocks[2].infer_start == blocks[2].start_frame - 32
    assert blocks[2].infer_end == blocks[2].end_frame + 4
    # Scene 1 final block -> preroll=32, crossfade_in=4, tail_overlap=0
    assert blocks[3].preroll == 32 and blocks[3].crossfade_in == 4 and blocks[3].tail_overlap == 0


def test_contiguous_completed_prefix_and_atomic_checkpoint(tmp_path: Path):
    blocks = plan_checkpoint_blocks([0] * 750, fps=25.0, block_sec=10.0)
    assert len(blocks) == 3
    # Write block 0 and block 2 (skipping block 1) -> contiguous prefix must stop at 1!
    for idx in (0, 2):
        p = block_video_path(tmp_path, idx)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"mp4bytes")
    write_json_atomic(tmp_path / "checkpoint.json", {"completed_blocks": [0, 2]})
    cp = load_checkpoint(tmp_path)
    assert cp is not None and cp["completed_blocks"] == [0, 2]
    pref_b, pref_f, paths = contiguous_completed_prefix(tmp_path, blocks, cp["completed_blocks"])
    assert pref_b == 1
    assert pref_f == blocks[0].owned_frames
    assert len(paths) == 1

    ok, free_gb, need_gb = check_free_disk_space(tmp_path, 60.0, "hq")
    assert free_gb > 0 and need_gb > 1.0 and isinstance(ok, bool)


def test_partial_revamp_discovery_and_resume_preview(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("VAC_GUI_SETTINGS", str(tmp_path / "settings.json"))
    src = tmp_path / "ceremony.mp4"
    src.write_bytes(b"fake-video")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    lib = library_mod.Library(out_dir)
    lib.gui_dir.mkdir(parents=True, exist_ok=True)
    (lib.gui_dir / "sources.json").write_text(json.dumps([str(src)]), encoding="utf-8")

    run_dir = out_dir / "_video_revamp" / "revamp_partial_1"
    (run_dir / "s1").mkdir(parents=True)
    restored = run_dir / "restored.mp4"
    ba = run_dir / "before_after.mp4"
    restored.write_bytes(b"partial-mp4")
    ba.write_bytes(b"partial-ba")
    (run_dir / "s1" / "clean_1x.mov").write_bytes(b"prores")
    (run_dir / "checkpoint.json").write_text(json.dumps({"completed_blocks": [0]}), encoding="utf-8")

    sid = library_mod.path_id(str(src))
    manifest = {
        "id": "revamp_partial_1",
        "source_id": sid,
        "source_path": str(src),
        "source_name": src.name,
        "start_sec": 600.0,
        "duration_sec": 10.0,
        "end_sec": 610.0,
        "requested_duration_sec": 42.0,
        "requested_end_sec": 642.0,
        "fps": 25.0,
        "preset": "hq",
        "preset_label": "High Quality",
        "stabilize": True,
        "white_balance": True,
        "crop_pillarbox": True,
        "block_sec": 10.0,
        "status": "partial",
        "resumable": True,
        "completed_blocks": 1,
        "total_blocks": 5,
        "tag": "ceremony",
        "created": "2026-12-16T12:00:00+00:00",
        "restored_path": str(restored),
        "before_after_path": str(ba),
        "has_audio": True,
        "width": 1568,
        "height": 1216,
        "size": 11,
        "elapsed_sec": 340.0,
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    app = create_app(output_dir=str(out_dir))
    with TestClient(app) as client:
        lib_data = client.get("/api/library", headers={"x-vac": "1"}).json()
        rev = lib_data["sources"][0]["revamps"][0]
        assert rev["status"] == "partial"
        assert rev["resumable"] is True
        assert rev["requested_duration_sec"] == 42.0

        est = client.get(
            f"/api/video-revamp/estimate?source_id={sid}&start_sec=600&duration_sec=42&preset=hq&block_sec=15",
            headers={"x-vac": "1"},
        ).json()
        assert est["block_sec"] == 15.0
        assert est["est_blocks"] == 3
        assert "disk_ok" in est and "free_disk_gb" in est

        prev = client.post(
            "/api/jobs/preview",
            json={"type": "revamp_video", "source_id": sid, "resume_run_id": "revamp_partial_1"},
            headers={"x-vac": "1"},
        )
        assert prev.status_code == 200
        disp = prev.json()["display"]
        assert "--resume_run_id revamp_partial_1" in disp
        assert "--duration 42" in disp
        assert "--block_sec 10" in disp

        # Storage reports both revamped HD deliverables AND checkpoint bytes separately
        (run_dir / "blocks").mkdir()
        (run_dir / "blocks" / "block_0000.mp4").write_bytes(b"x" * 2048)
        st = client.get("/api/storage", headers={"x-vac": "1"}).json()
        row = st["videos"][0]
        assert row["revamps"] == 1
        assert row["revamped"] > 0
        assert row["checkpoints"] >= 2048
        assert row["checkpoint_runs"] == 1
        assert st["totals"]["checkpoints"] == row["checkpoints"]

        # Discarding checkpoints frees blocks & clean_1x while keeping playable partial MP4s intact
        dc = client.post("/api/storage/discard-checkpoints", headers={"x-vac": "1"})
        assert dc.status_code == 200
        assert dc.json()["freed"] >= 2048
        assert restored.is_file() and ba.is_file()
        assert not (run_dir / "blocks").exists()
        assert not (run_dir / "s1" / "clean_1x.mov").exists()
        st2 = client.get("/api/storage", headers={"x-vac": "1"}).json()
        assert st2["totals"]["checkpoints"] == 0
        rev_after = client.get("/api/library", headers={"x-vac": "1"}).json()["sources"][0]["revamps"][0]
        assert rev_after["resumable"] is False


def test_revamp_estimate_and_commands_with_face_anchoring(tmp_path: Path):
    base = estimate_revamp(15.0, fps=30.0, preset="hq", source_kind="tape", include_faces=False)
    comb = estimate_revamp(15.0, fps=30.0, preset="hq", source_kind="tape", include_faces=True)
    assert comb["include_faces"] is True
    assert comb["face_est_seconds"] > 60
    assert comb["face_est_label"]
    assert comb["est_seconds"] > base["est_seconds"]

    stills = str(tmp_path / "stills")
    argv_comb = commands.revamp_video_argv(
        "/tmp/tape.mp4", "/tmp/out", "src123", 636.0, 15.0,
        preset="hq", stills_dir=stills, mouth_preserve=0.45,
    )
    assert "--stills_dir" in argv_comb and stills in argv_comb
    assert "--mouth_preserve" in argv_comb

    argv_an = commands.anchor_faces_analyze_argv(
        "/tmp/out", "rev_1", stills, rescan_gallery=True,
    )
    assert "video_audio_cleaner.faces.anchor_cli" in argv_an
    assert "analyze" in argv_an and "--rescan_gallery" in argv_an
    assert commands.display(argv_an).startswith("anchor-faces analyze ")

    argv_ap = commands.anchor_faces_apply_argv(
        "/tmp/out", "rev_1", "ana_test1",
        decisions={
            "merge_people": {"person_01": ["person_16"]},
            "excluded_filenames": ["bad.jpg"],
            "only_person_ids": ["person_01"],
            "display_names": {"person_01": "Rachel"},
            "mouth_preserve": 0.42,
            "tag": "anchored",
        },
    )
    assert "apply" in argv_ap
    assert "--decisions_json" in argv_ap
    assert commands.display(argv_ap).startswith("anchor-faces apply ")


def test_face_anchoring_api_preview_analysis_and_library_attribution(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("VAC_GUI_SETTINGS", str(tmp_path / "settings.json"))
    src = tmp_path / "wedding.mp4"
    src.write_bytes(b"fake-video")
    stills_dir = tmp_path / "stills"
    stills_dir.mkdir()
    (stills_dir / "photo1.jpg").write_bytes(b"jpg")

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    lib = library_mod.Library(out_dir)
    lib.gui_dir.mkdir(parents=True, exist_ok=True)
    (lib.gui_dir / "sources.json").write_text(json.dumps([str(src)]), encoding="utf-8")
    sid = library_mod.path_id(str(src))

    # Base revamp + anchored revamp manifests
    base_dir = out_dir / "_video_revamp" / "rev_base"
    base_dir.mkdir(parents=True)
    (base_dir / "restored.mp4").write_bytes(b"base-mp4")
    (base_dir / "before_after.mp4").write_bytes(b"base-ba")
    (base_dir / "manifest.json").write_text(json.dumps({
        "id": "rev_base",
        "source_id": sid,
        "source_path": str(src),
        "source_name": src.name,
        "start_sec": 636.0,
        "duration_sec": 15.0,
        "end_sec": 651.0,
        "fps": 25.0,
        "preset": "hq",
        "preset_label": "High Quality",
        "stabilize": True,
        "white_balance": True,
        "restored_path": str(base_dir / "restored.mp4"),
        "before_after_path": str(base_dir / "before_after.mp4"),
        "width": 1568,
        "height": 1216,
    }), encoding="utf-8")

    anc_dir = out_dir / "_video_revamp" / "rev_anc"
    anc_dir.mkdir(parents=True)
    (anc_dir / "restored.mp4").write_bytes(b"anc-mp4")
    (anc_dir / "before_after.mp4").write_bytes(b"anc-ba")
    (anc_dir / "manifest.json").write_text(json.dumps({
        "id": "rev_anc",
        "source_id": sid,
        "source_path": str(src),
        "source_name": src.name,
        "start_sec": 636.0,
        "duration_sec": 15.0,
        "end_sec": 651.0,
        "fps": 25.0,
        "preset": "hq",
        "preset_label": "High Quality",
        "stabilize": True,
        "white_balance": True,
        "anchored_faces": True,
        "base_revamp_id": "rev_base",
        "stills_dir": str(stills_dir),
        "attribution": [
            {
                "person_id": "person_01",
                "display_name": "Rachel",
                "summary": "Taking faces of Rachel from photo1.jpg",
                "photo_count": 1,
                "sample_photos": ["photo1.jpg"],
            },
        ],
        "restored_path": str(anc_dir / "restored.mp4"),
        "before_after_path": str(anc_dir / "before_after.mp4"),
        "width": 1568,
        "height": 1216,
    }), encoding="utf-8")

    # Fake completed analysis directory
    an_dir = out_dir / "_faces_analyze" / "ana_abc123"
    an_dir.mkdir(parents=True)
    review_payload = {
        "analysis_id": "ana_abc123",
        "base_revamp_id": "rev_base",
        "stills_dir": str(stills_dir),
        "attribution": [{"person_id": "person_01", "display_name": "Rachel", "enabled_default": True}],
        "est_seconds": 120.0,
    }
    (an_dir / "review.json").write_text(json.dumps(review_payload), encoding="utf-8")

    app = create_app(output_dir=str(out_dir))
    with TestClient(app) as client:
        lib_data = client.get("/api/library", headers={"x-vac": "1"}).json()
        revs = {r["id"]: r for r in lib_data["sources"][0]["revamps"]}
        assert revs["rev_base"]["anchored_faces"] is False
        assert revs["rev_anc"]["anchored_faces"] is True
        assert revs["rev_anc"]["base_revamp_id"] == "rev_base"
        assert revs["rev_anc"]["attribution"][0]["display_name"] == "Rachel"

        est = client.get(
            f"/api/video-revamp/estimate?source_id={sid}&start_sec=636&duration_sec=15&preset=hq&include_faces=true",
            headers={"x-vac": "1"},
        )
        assert est.status_code == 200
        assert est.json()["include_faces"] is True
        assert est.json()["face_est_seconds"] > 60

        # Combined revamp preview
        p_comb = client.post(
            "/api/jobs/preview",
            json={
                "type": "revamp_video",
                "source_id": sid,
                "start_sec": 636,
                "duration_sec": 15,
                "preset": "hq",
                "stills_dir": str(stills_dir),
                "mouth_preserve": 0.42,
            },
            headers={"x-vac": "1"},
        )
        assert p_comb.status_code == 200
        assert "--stills_dir" in p_comb.json()["display"]

        # Standalone analyze preview
        p_an = client.post(
            "/api/jobs/preview",
            json={"type": "anchor_faces_analyze", "base_revamp_id": "rev_base", "stills_dir": str(stills_dir)},
            headers={"x-vac": "1"},
        )
        assert p_an.status_code == 200
        assert "anchor-faces analyze" in p_an.json()["display"]

        # Fetch saved analysis review
        rev_resp = client.get("/api/faces/analysis/ana_abc123", headers={"x-vac": "1"})
        assert rev_resp.status_code == 200
        assert rev_resp.json()["base_revamp_id"] == "rev_base"
        assert client.get("/api/faces/analysis/ana_missing", headers={"x-vac": "1"}).status_code == 404
        assert client.get("/api/faces/analysis/badid", headers={"x-vac": "1"}).status_code == 400

        # Standalone apply preview
        p_ap = client.post(
            "/api/jobs/preview",
            json={
                "type": "anchor_faces",
                "base_revamp_id": "rev_base",
                "analysis_id": "ana_abc123",
                "decisions": {
                    "merge_people": {"person_01": ["person_16"]},
                    "excluded_filenames": ["blur.jpg"],
                    "only_person_ids": ["person_01"],
                    "display_names": {"person_01": "Rachel"},
                    "mouth_preserve": 0.45,
                    "tag": "ceremony faces",
                },
            },
            headers={"x-vac": "1"},
        )
        assert p_ap.status_code == 200
        disp_ap = p_ap.json()["display"]
        assert "anchor-faces apply" in disp_ap
        assert "--analysis_id ana_abc123" in disp_ap


def test_live_in_progress_revamp_preview_api_and_job_checkpoint_event(tmp_path: Path, monkeypatch):
    from video_audio_cleaner.gui.jobs import JobQueue

    monkeypatch.setenv("VAC_GUI_SETTINGS", str(tmp_path / "settings.json"))
    src = tmp_path / "ceremony.mp4"
    src.write_bytes(b"fake-video")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    lib = library_mod.Library(out_dir)
    lib.gui_dir.mkdir(parents=True, exist_ok=True)
    (lib.gui_dir / "sources.json").write_text(json.dumps([str(src)]), encoding="utf-8")
    sid = library_mod.path_id(str(src))

    run_dir = out_dir / "_video_revamp" / "rev_live_1"
    run_dir.mkdir(parents=True)
    (run_dir / "restored.mp4").write_bytes(b"live-mp4-block-2")
    (run_dir / "manifest.json").write_text(json.dumps({
        "id": "rev_live_1",
        "source_id": sid,
        "source_path": str(src),
        "source_name": src.name,
        "start_sec": 600.0,
        "duration_sec": 20.0,
        "end_sec": 620.0,
        "requested_duration_sec": 120.0,
        "requested_end_sec": 720.0,
        "fps": 25.0,
        "preset": "hq",
        "preset_label": "High Quality",
        "stabilize": True,
        "white_balance": True,
        "status": "in_progress",
        "preview_rev": 2,
        "completed_blocks": 2,
        "total_blocks": 12,
        "restored_path": str(run_dir / "restored.mp4"),
        "before_after_path": str(run_dir / "before_after.mp4"),
        "width": 1568,
        "height": 1216,
    }), encoding="utf-8")

    # Verify JobQueue handles `checkpoint` events and invokes `on_checkpoint`
    seen = []
    q = JobQueue(on_checkpoint=lambda j: seen.append(j["checkpoint"]["preview_rev"]))
    fake_job = {"messages": [], "windows_done": []}
    handled = q._handle(fake_job, {
        "event": "checkpoint",
        "revamp_id": "rev_live_1",
        "source_id": sid,
        "completed_blocks": 2,
        "total_blocks": 12,
        "completed_sec": 20.0,
        "total_sec": 120.0,
        "restored_path": str(run_dir / "restored.mp4"),
        "preview_rev": 2,
    })
    assert handled is True
    assert fake_job["checkpoint"]["completed_blocks"] == 2
    assert seen == [2]

    app = create_app(output_dir=str(out_dir))
    with TestClient(app) as client:
        r = client.get("/api/video-revamp/rev_live_1", headers={"x-vac": "1"})
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "in_progress"
        assert data["preview_rev"] == 2
        assert data["has_before_after"] is False
        assert data["duration_sec"] == 20.0
        assert data["requested_duration_sec"] == 120.0
        assert client.get("/api/video-revamp/does_not_exist", headers={"x-vac": "1"}).status_code == 404


def test_face_attribution_enrichment_backfills_per_person_grades(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("VAC_GUI_SETTINGS", str(tmp_path / "settings.json"))
    src = tmp_path / "wedding.mp4"
    src.write_bytes(b"fake-video")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    lib = library_mod.Library(out_dir)
    lib.gui_dir.mkdir(parents=True, exist_ok=True)
    (lib.gui_dir / "sources.json").write_text(json.dumps([str(src)]), encoding="utf-8")
    sid = library_mod.path_id(str(src))

    run_dir = out_dir / "_video_revamp" / "rev_faces_grade_1"
    run_dir.mkdir(parents=True)
    (run_dir / "restored.mp4").write_bytes(b"anchored-mp4")
    (run_dir / "before_after.mp4").write_bytes(b"anchored-ba")

    # Legacy manifest attribution without grade/gain/change_pct (like runs completed before grading)
    manifest = {
        "id": "rev_faces_grade_1",
        "source_id": sid,
        "source_path": str(src),
        "source_name": src.name,
        "start_sec": 600.0,
        "duration_sec": 30.0,
        "end_sec": 630.0,
        "fps": 25.0,
        "preset": "hq",
        "preset_label": "High Quality",
        "anchored_faces": True,
        "restored_path": str(run_dir / "restored.mp4"),
        "before_after_path": str(run_dir / "before_after.mp4"),
        "attribution": [
            {"person_id": "person_01", "display_name": "Yossi", "photo_count": 5, "accepted_frames": 200},
            {"person_id": "person_02", "display_name": "Rabi", "photo_count": 4, "accepted_frames": 80},
        ],
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    # likeness_report.json with two tracks for Yossi (merged cluster) and one lower-gain track for Rabi
    report = {
        "per_track": [
            {
                "track_id": 1, "person_id": "person_01", "display_name": "Yossi",
                "num_frames": 150, "accepted_frames": 150,
                "mean_likeness": 96.0, "mean_delta_gain": 0.30, "mean_s_scan": 0.72,
            },
            {
                "track_id": 2, "person_id": "person_99", "display_name": "Yossi",
                "num_frames": 50, "accepted_frames": 50,
                "mean_likeness": 92.0, "mean_delta_gain": 0.26, "mean_s_scan": 0.76,
            },
            {
                "track_id": 3, "person_id": "person_02", "display_name": "Rabi",
                "num_frames": 100, "accepted_frames": 80,
                "mean_likeness": 66.0, "mean_delta_gain": 0.08, "mean_s_scan": 0.90,
            },
        ],
    }
    (run_dir / "likeness_report.json").write_text(json.dumps(report), encoding="utf-8")

    data = lib.rescan()
    attrs = {a["display_name"]: a for a in data["sources"][0]["revamps"][0]["attribution"]}

    yossi = attrs["Yossi"]
    assert yossi["total_frames"] == 200
    assert yossi["accepted_frames"] == 200
    assert yossi["coverage_pct"] == 100.0
    assert yossi["mean_likeness"] == 95.0  # frame-weighted (150*96 + 50*92)/200
    assert yossi["mean_delta_gain"] == 0.29
    assert yossi["change_pct"] == 27.0     # (1 - (150*0.72 + 50*0.76)/200) * 100
    assert yossi["grade"] == "A+"

    rabi = attrs["Rabi"]
    assert rabi["total_frames"] == 100
    assert rabi["coverage_pct"] == 80.0
    assert rabi["mean_likeness"] == 66.0
    assert rabi["change_pct"] == 10.0
    assert rabi["grade"] == "C"


def test_cast_prior_track_rescue_recovers_blurry_confirmed_cast_without_collisions():
    from video_audio_cleaner.faces.track_rescue import rescue_cast_prior_tracks

    tracks = [
        # Blurry opening track of Yossi: sim=0.247 (<0.30) but huge margin 0.111 -> should rescue!
        {
            "track_id": 1, "start_frame": 0, "end_frame": 8, "median_face_w": 171.0,
            "person_id": None, "best_candidate_pid": "person_02", "best_sim": 0.2475, "margin": 0.1105,
        },
        # Strongly confirmed Yossi track later in clip
        {
            "track_id": 4, "start_frame": 66, "end_frame": 128, "median_face_w": 230.0,
            "person_id": "person_02", "best_candidate_pid": "person_02", "best_sim": 0.62, "margin": 0.35,
        },
        # Overlapping weak track of Yossi -> must NOT rescue (same-frame exclusivity)
        {
            "track_id": 5, "start_frame": 70, "end_frame": 90, "median_face_w": 120.0,
            "person_id": None, "best_candidate_pid": "person_02", "best_sim": 0.25, "margin": 0.12,
        },
        # Unconfirmed bystander with high margin -> must NOT rescue
        {
            "track_id": 6, "start_frame": 200, "end_frame": 240, "median_face_w": 120.0,
            "person_id": None, "best_candidate_pid": "person_99", "best_sim": 0.27, "margin": 0.14,
        },
        # Tiny distant head (w=20 < 48) -> must NOT rescue
        {
            "track_id": 7, "start_frame": 300, "end_frame": 340, "median_face_w": 20.0,
            "person_id": None, "best_candidate_pid": "person_02", "best_sim": 0.28, "margin": 0.15,
        },
        # Weak margin (0.04 < 0.10) -> must NOT rescue
        {
            "track_id": 8, "start_frame": 400, "end_frame": 440, "median_face_w": 140.0,
            "person_id": None, "best_candidate_pid": "person_02", "best_sim": 0.26, "margin": 0.04,
        },
    ]
    rescued = rescue_cast_prior_tracks(tracks)
    assert rescued == [1]
    assert tracks[0]["person_id"] == "person_02"
    assert tracks[0]["rescued_cast_prior"] is True
    for idx in (2, 3, 4, 5):
        assert tracks[idx]["person_id"] is None




