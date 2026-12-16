"""Worker virtualenv discovery and macOS swap-growth guard.

Swap guard adapted from /Users/ofir/git/colorize_pictures_v2/colorize/pipeline/faceref.py:
monitors `sysctl -n vm.swapusage` while a heavy GPU subprocess runs and terminates it
cleanly if macOS swap grows past `swap_limit_gb`.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SWAP_LIMIT_GB = 10.0


class SwapGuardError(RuntimeError):
    """Raised when a heavy ML worker causes macOS swap growth past the configured limit."""


def swap_used_mb() -> float:
    try:
        out = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, timeout=5).stdout
        return float(out.split("used =")[1].split("M")[0])
    except Exception:
        return 0.0


def faces_python() -> Path:
    env_override = os.environ.get("VAC_FACES_PYTHON")
    if env_override and Path(env_override).exists():
        return Path(env_override)
    p = REPO_ROOT / ".venvs" / "faces" / "bin" / "python"
    if p.exists():
        return p
    raise FileNotFoundError(f"Faces worker venv not found at {p}. Create it with: uv venv .venvs/faces --python 3.12")


def mlx_python() -> Path:
    env_override = os.environ.get("VAC_MLX_PYTHON")
    if env_override and Path(env_override).exists():
        return Path(env_override)
    for cand in (
        REPO_ROOT / ".venvs" / "mlx" / "bin" / "python",
        Path("/Users/ofir/git/colorize_pictures_v2/.venv/bin/python"),
    ):
        if cand.exists():
            return cand
    raise FileNotFoundError("MLX worker venv not found (.venvs/mlx or colorize_pictures_v2/.venv)")


def pulid_root() -> Optional[Path]:
    root = Path(os.environ.get("COLORIZE_PULID", Path.home() / ".cache" / "colorize" / "pulid"))
    if (root / "venv" / "bin" / "python").exists() and (root / "repo" / "flux").is_dir():
        return root
    return None


def run_guarded(
    argv: list[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[dict[str, str]] = None,
    log_path: Optional[Path] = None,
    swap_limit_gb: float = DEFAULT_SWAP_LIMIT_GB,
    on_line: Optional[Callable[[str], None]] = None,
) -> float:
    """Run a subprocess under the macOS swap guard; returns peak swap delta in MB."""
    full_env = {**os.environ, **(env or {})}
    log_file = open(log_path, "w", encoding="utf-8") if log_path else None
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd) if cwd else None,
            env=full_env,
            stdout=subprocess.PIPE,
            stderr=log_file if log_file else subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        swap0 = swap_used_mb()
        peak_delta = [0.0]
        stopped = threading.Event()

        def watch():
            while proc.poll() is None:
                delta = swap_used_mb() - swap0
                if delta > peak_delta[0]:
                    peak_delta[0] = delta
                if delta > swap_limit_gb * 1024:
                    stopped.set()
                    proc.kill()
                    return
                time.sleep(2.0)

        t = threading.Thread(target=watch, daemon=True)
        t.start()
        assert proc.stdout is not None
        for line in proc.stdout:
            if on_line:
                on_line(line.rstrip("\n"))
        proc.wait()
        t.join(timeout=3.0)
    finally:
        if log_file:
            log_file.close()

    if stopped.is_set():
        raise SwapGuardError(
            f"Stopped worker: macOS swap grew past {swap_limit_gb:g} GB (peak +{peak_delta[0] / 1024:.1f} GB)."
        )
    if proc.returncode != 0:
        tail = ""
        if log_path and log_path.exists():
            lines = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            tail = "\n".join(lines[-8:])
        raise RuntimeError(f"Worker exited with code {proc.returncode}:\n{tail}")
    return peak_delta[0]
