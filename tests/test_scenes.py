"""Tests for VHS-friendly scene-change detection, prep caching, and API endpoint."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from video_audio_cleaner.gui import library as library_mod
from video_audio_cleaner.gui.app import create_app
from video_audio_cleaner.scenes import (
    FRAME_H,
    FRAME_W,
    _extract_frame_features,
    detect_cuts_from_features,
    read_scenes_file,
    write_scenes_file,
)


def _solid_scene(n: int, rgb: tuple[int, int, int], seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = np.zeros((n, FRAME_H, FRAME_W, 3), dtype=np.float32)
    base[..., 0] = rgb[0]
    base[..., 1] = rgb[1]
    base[..., 2] = rgb[2]
    # Add gentle VHS grain & subtle illumination drift
    noise = rng.normal(0.0, 4.0, size=base.shape)
    return np.clip(base + noise, 0, 255).astype(np.uint8)


def test_detect_cuts_catches_real_cuts_and_rejects_camera_flashes():
    # Scene A (0..5s, warm hall) -> 2-frame white camera flash at 2.5s (should be rejected!)
    # -> hard cut at 5.0s to Scene B (5..10s, cool outdoor blue/green)
    # -> hard cut at 10.0s to Scene C (10..15s, dark dance floor)
    fps = 10.0
    a = _solid_scene(50, (195, 160, 120), seed=1)
    # Inject 2-frame bright camera flash at frames 25, 26
    a[25:27] = 250
    b = _solid_scene(50, (45, 130, 195), seed=2)
    c = _solid_scene(50, (30, 25, 40), seed=3)
    frames = np.concatenate([a, b, c], axis=0)

    h, g = _extract_frame_features(frames)
    cuts = detect_cuts_from_features(h, g, fps=fps)
    times = [x["t"] for x in cuts]

    # Must detect cuts near 5.0 s and 10.0 s, and MUST NOT trigger on the 2.5 s camera flash!
    assert not any(abs(t - 2.5) < 0.8 for t in times), f"Camera flash falsely flagged: {cuts}"
    assert any(abs(t - 5.0) <= 0.2 for t in times), f"Missed 5.0s cut: {cuts}"
    assert any(abs(t - 10.0) <= 0.2 for t in times), f"Missed 10.0s cut: {cuts}"
    assert len(cuts) == 2
    assert all(x["score"] >= 0.5 for x in cuts)


def test_scenes_cache_roundtrip_and_api_endpoint(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("VAC_GUI_SETTINGS", str(tmp_path / "settings.json"))
    src = tmp_path / "tape.mp4"
    src.write_bytes(b"fake-video")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    lib = library_mod.Library(out_dir)
    lib.gui_dir.mkdir(parents=True, exist_ok=True)
    (lib.gui_dir / "sources.json").write_text(json.dumps([str(src)]), encoding="utf-8")
    sid = library_mod.path_id(str(src))

    app = create_app(output_dir=str(out_dir))
    with TestClient(app) as client:
        # Before scan: scenes is None on library source and ready=False on endpoint
        lib_before = client.get("/api/library", headers={"x-vac": "1"}).json()
        assert lib_before["sources"][0]["scenes"] is None
        r0 = client.get(f"/api/sources/{sid}/scenes", headers={"x-vac": "1"})
        assert r0.status_code == 200 and r0.json() == {"ready": False, "cuts": []}

        # Preview a scenes-only prep job
        prev = client.post(
            "/api/jobs/preview",
            json={"type": "prep", "source_id": sid, "kinds": ["scenes"]},
            headers={"x-vac": "1"},
        )
        assert prev.status_code == 200
        assert "scenes" in prev.json()["display"]

        # Write cached scenes JSON & verify rescan + API return it
        scenes_path = out_dir / "_gui" / "cache" / "scenes" / f"{sid}.json"
        payload = {"version": 1, "sample_fps": 10.0, "duration_sec": 120.0, "cuts": [{"t": 12.4, "score": 0.72}]}
        write_scenes_file(scenes_path, payload)
        assert read_scenes_file(scenes_path)["cuts"][0]["t"] == 12.4

        lib_after = client.post("/api/library/rescan", headers={"x-vac": "1"}).json()
        assert lib_after["sources"][0]["scenes"] == {"ready": True, "count": 1}

        r1 = client.get(f"/api/sources/{sid}/scenes", headers={"x-vac": "1"}).json()
        assert r1["ready"] is True
        assert r1["cuts"] == [{"t": 12.4, "score": 0.72}]
