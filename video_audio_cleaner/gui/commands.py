"""GUI requests → exact CLI command lines.

The GUI never does anything the CLI cannot: every job is one of these argv
lists, validated against the real parsers before it is queued, and shown to
the user so it can be copied and run by hand.
"""
import json
import sys
from pathlib import Path

from .. import cli, tune
from ..timeparse import format_time_filename

PYTHON = sys.executable
# Set by the GUI itself; an override may not change them.
RESERVED = {"--output_dir", "--progress", "--autotune", "--source", "--keep_candidates",
            "--from_candidate", "--separate_music", "--tag", "--output", "-o",
            "--skip_first_n_sec", "--process_n_seconds", "--autotune_dir", "--keep_temp",
            "--help", "-h"}


def seconds(value):
    """A time for the command line: plain seconds, no float noise."""
    text = f"{float(value):.3f}".rstrip("0").rstrip(".")
    return text or "0"


def window_label(start, end):
    return f"{format_time_filename(start)}-{format_time_filename(end)}"


def _check(parser, argv):
    try:
        parser.parse_args(argv)
    except SystemExit:
        raise ValueError("The command line would be refused: " + " ".join(argv)) from None


def _option_strings(parser):
    return {s for a in parser._actions for s in a.option_strings}  # noqa: SLF001


def overrides_argv(overrides, autotune):
    """{"--atten_lim_db": 10, "--declick": true} → ["--atten_lim_db=10", "--declick"]."""
    known = _option_strings(cli.build_parser())
    out = []
    for flag, value in (overrides or {}).items():
        if flag not in known:
            raise ValueError(f"Unknown option {flag}")
        if flag in RESERVED:
            raise ValueError(f"{flag} is set by the form itself")
        if autotune and flag in cli.AUTOTUNED_OPTIONS:
            raise ValueError(f"{flag} is chosen by autotune; turn autotune off to set it")
        if value is True:
            out.append(flag)
        elif value is False or value is None or value == "":
            continue
        else:
            out.append(f"{flag}={value}")
    return out


# Background music stays unless the user asks to remove it: the voices are separated from
# it (Demucs), cleaned on their own, and the music goes back in at its original level.
KEEP_MUSIC_LEVEL_DB = 0.0


def clean_argv(source_path, output_dir, start_sec=None, duration_sec=None, autotune=True,
               source_kind=None, separate_music=False, tag=None, output=None,
               normalize=True, overrides=None, music_level_db=None):
    args = [str(source_path), "--output_dir", str(output_dir), "--progress", "json"]
    if normalize and "--normalize" not in (overrides or {}):
        args.append("--normalize")
    if start_sec:
        args += ["--skip_first_n_sec", seconds(start_sec)]
    if duration_sec:
        args += ["--process_n_seconds", seconds(duration_sec)]
    if autotune:
        if source_kind not in ("tape", "digital"):
            raise ValueError("Autotune needs the source kind: tape or digital")
        args += ["--autotune", "--source", source_kind, "--keep_candidates"]
    if separate_music:
        args.append("--separate_music")
        if music_level_db is not None and "--music_level_db" not in (overrides or {}):
            args.append(f"--music_level_db={music_level_db:g}")
    if tag:
        args += ["--tag", tag]
    if output:
        args += ["--output", output]
    args += overrides_argv(overrides, autotune)
    _check(cli.build_parser(), args)
    return [PYTHON, "-m", "video_audio_cleaner.cli", *args]


def candidate_argv(source_path, output_dir, plan_path, window, index, tag=None):
    args = [str(source_path), "--output_dir", str(output_dir), "--progress", "json",
            "--normalize", "--from_candidate", str(plan_path), window, str(int(index))]
    if tag:
        args += ["--tag", tag]
    _check(cli.build_parser(), args)
    return [PYTHON, "-m", "video_audio_cleaner.cli", *args]


def tune_argv(source_path, output_dir, windows, source_kind, separate_music=False, music_levels=None):
    if source_kind not in ("tape", "digital"):
        raise ValueError("Tuning needs the source kind: tape or digital")
    if not windows:
        raise ValueError("Give at least one window")
    labels = [window_label(w["start_sec"], w["end_sec"]) for w in windows]
    out_dir = tune.default_tune_dir(output_dir, source_path, separate_music)
    args = [str(source_path), *labels, "--out_dir", str(out_dir), "--source", source_kind,
            "--keep_candidates", "--progress", "json"]
    if separate_music:
        args.append("--separate_music")
        if music_levels is not None:
            args.append(f"--music_levels={music_levels}")
    _check(tune.build_parser(), args)
    return [PYTHON, "-m", "video_audio_cleaner.tune", *args]


def prep_argv(source_path, cache_dir, source_id, kinds=("proxy", "thumbs", "peaks")):
    return [PYTHON, "-m", "video_audio_cleaner.prep", *kinds, "--source", str(source_path),
            "--cache", str(cache_dir), "--id", source_id, "--progress", "json"]


def export_argv(project_path, reencode=False, estimate=False):
    """The budget, codec and the rest travel in the project file, so the command stays
    short and reproducible."""
    args = [str(project_path), "--progress", "json"]
    if reencode:
        args.append("--reencode")
    if estimate:
        args.append("--estimate")
    return [PYTHON, "-m", "video_audio_cleaner.export", *args]


def display(argv):
    """The argv as the user would type it (clean-audio …, not python -m …)."""
    import shlex
    names = {"video_audio_cleaner.cli": "clean-audio", "video_audio_cleaner.tune":
             "clean-audio-tune", "video_audio_cleaner.export": "clean-audio-export",
             "video_audio_cleaner.scene_export": "export-scene",
             "video_audio_cleaner.subtitles_cli": "clean-audio-subtitles",
             "video_audio_cleaner.faces.revamp_cli": "revamp-video",
             "video_audio_cleaner.faces.anchor_cli": "anchor-faces",
             "video_audio_cleaner.prep": "python -m video_audio_cleaner.prep"}
    if len(argv) > 2 and argv[1] == "-m" and argv[2] in names:
        argv = [names[argv[2]], *argv[3:]]
    # --progress json is how the GUI listens, not something to type by hand.
    argv = [a for i, a in enumerate(argv)
            if not (a == "--progress" or (i and argv[i - 1] == "--progress"))]
    return shlex.join(argv)


def preview_name(source_path, start_sec, duration_sec, file_duration, tag=None):
    has_window = bool(start_sec) or duration_sec is not None
    return cli.derive_output_name(str(source_path), start_sec or 0.0, duration_sec,
                                  file_duration, has_window, False, False, tag)


def cli_schema():
    """The clean-audio options, for the form's Advanced section."""
    parser = cli.build_parser()
    groups = {}
    for group in parser._action_groups:  # noqa: SLF001
        for action in group._group_actions:  # noqa: SLF001
            groups[action.dest] = group.title
    out = []
    for a in parser._actions:  # noqa: SLF001
        if not a.option_strings or a.dest == "help":
            continue
        flag = max(a.option_strings, key=len)
        if flag in RESERVED:
            continue
        kind = "flag" if a.nargs == 0 else ("choice" if a.choices else "value")
        default = a.default
        if isinstance(default, float) and default != default:
            default = None
        out.append({"dest": a.dest, "flag": flag, "kind": kind,
                    "default": default if isinstance(default, (str, int, float, bool,
                                                               type(None))) else str(default),
                    "choices": list(a.choices) if a.choices else None,
                    "help": a.help, "group": groups.get(a.dest),
                    "autotuned": flag in cli.AUTOTUNED_OPTIONS})
    return out


# ------------------------------------------------------------------ subtitles
def subtitles_argv(source_path, output_dir, source_id, start, end, replace="missing", model="large-v3",
                   language="auto", audio=None, audio_start=0.0, channel="mix"):
    from .. import subtitles_cli
    args = ["transcribe", str(source_path), "--output_dir", str(output_dir), "--id", source_id,
            "--start", seconds(start), "--end", seconds(end), "--replace", replace, "--model", model,
            "--language", language, "--channel", channel, "--progress", "json"]
    if audio:
        args += ["--audio", str(audio), "--audio_start", seconds(audio_start)]
    _check(subtitles_cli.build_parser(), args)
    return [PYTHON, "-m", "video_audio_cleaner.subtitles_cli", *args]


def translate_argv(output_dir, source_id, to, start=None, end=None, mode="missing", replace_edited=False,
                   context=None):
    from .. import subtitles_cli
    args = ["translate", "--output_dir", str(output_dir), "--id", source_id, "--to", to, "--mode", mode,
            "--progress", "json"]
    if start is not None and end is not None:
        args += ["--start", seconds(start), "--end", seconds(end)]
    if replace_edited:
        args.append("--replace_edited")
    if context:
        args += ["--context", json.dumps(context, ensure_ascii=False)]
    _check(subtitles_cli.build_parser(), args)
    return [PYTHON, "-m", "video_audio_cleaner.subtitles_cli", *args]


def subtitles_setup_argv(what):
    args = ["setup", "--download", what, "--progress", "json"]
    return [PYTHON, "-m", "video_audio_cleaner.subtitles_cli", *args]


# ------------------------------------------------------------------ video revamp (FlashVSR v1.1)
def faces_python():
    """Return the isolated `.venvs/faces` Python executable when present, else current Python."""
    repo_root = Path(__file__).resolve().parents[2]
    cand = repo_root / ".venvs" / "faces" / "bin" / "python"
    return str(cand) if cand.is_file() else PYTHON


def revamp_video_argv(source_path, output_dir, source_id, start_sec, duration_sec,
                      preset="hq", stabilize=True, white_balance=True, crop_pillarbox=True,
                      tag=None, block_sec=10.0, resume_run_id=None,
                      stills_dir=None, mouth_preserve=0.42):
    if preset not in ("hq", "fast"):
        raise ValueError("Preset must be 'hq' or 'fast'")
    if float(duration_sec) <= 0:
        raise ValueError("Duration must be greater than zero")
    bsec = max(5.0, min(60.0, float(block_sec)))
    args = [
        str(source_path),
        "--output_dir", str(output_dir),
        "--source_id", str(source_id),
        "--start", seconds(start_sec),
        "--duration", seconds(duration_sec),
        "--preset", preset,
        "--stabilize" if stabilize else "--no-stabilize",
        "--white_balance" if white_balance else "--no-white_balance",
        "--crop_pillarbox" if crop_pillarbox else "--no-crop_pillarbox",
        "--block_sec", seconds(bsec),
        "--progress", "json",
    ]
    if resume_run_id:
        args += ["--resume_run_id", str(resume_run_id).strip()]
    if stills_dir:
        args += ["--stills_dir", str(stills_dir), "--mouth_preserve", seconds(mouth_preserve)]
    if tag:
        args += ["--tag", str(tag).strip()]
    return [faces_python(), "-m", "video_audio_cleaner.faces.revamp_cli", *args]


def anchor_faces_analyze_argv(output_dir, base_revamp_id, stills_dir, rescan_gallery=False):
    args = [
        "analyze",
        "--output_dir", str(output_dir),
        "--base_revamp_id", str(base_revamp_id),
        "--stills_dir", str(stills_dir),
        "--progress", "json",
    ]
    if rescan_gallery:
        args.append("--rescan_gallery")
    return [faces_python(), "-m", "video_audio_cleaner.faces.anchor_cli", *args]


def anchor_faces_apply_argv(output_dir, base_revamp_id, analysis_id, decisions=None):
    args = [
        "apply",
        "--output_dir", str(output_dir),
        "--base_revamp_id", str(base_revamp_id),
        "--analysis_id", str(analysis_id),
        "--decisions_json", json.dumps(decisions or {}, ensure_ascii=False),
        "--progress", "json",
    ]
    return [faces_python(), "-m", "video_audio_cleaner.faces.anchor_cli", *args]


# ------------------------------------------------------------------ single-scene share export
def export_scene_argv(
    source_path, output_dir, source_id, start_sec, end_sec,
    *,
    title="",
    preset="whatsapp",
    codec="h264",
    max_mb=None,
    revamp_id=None,
    video_path=None,
    video_start_sec=0.0,
    picture_label="Original video",
    cleaned_audio_path=None,
    cleaned_audio_start_sec=0.0,
    cleaned_audio_duration_sec=0.0,
    audio_label="Original sound",
    subtitle_lang=None,
    subtitle_mode="none",
    normalize_audio=True,
    fade_sec=0.3,
):
    from .. import scene_export
    if float(end_sec) <= float(start_sec) + 0.1:
        raise ValueError("End time must be after start time")
    args = [
        str(source_path),
        "--output_dir", str(output_dir),
        "--source_id", str(source_id),
        "--start", seconds(start_sec),
        "--end", seconds(end_sec),
        "--preset", preset,
        "--codec", codec,
        "--picture_label", str(picture_label or "Original video"),
        "--audio_label", str(audio_label or "Original sound"),
        "--subtitle_mode", subtitle_mode,
        "--normalize_audio" if normalize_audio else "--no-normalize_audio",
        "--fade_sec", seconds(fade_sec or 0.0),
        "--progress", "json",
    ]
    if title:
        args += ["--title", str(title).strip()]
    if max_mb is not None and float(max_mb) > 0:
        args += ["--max_mb", seconds(max_mb)]
    if revamp_id:
        args += ["--revamp_id", str(revamp_id)]
    if video_path:
        args += ["--video_path", str(video_path), "--video_start_sec", seconds(video_start_sec)]
    if cleaned_audio_path:
        args += [
            "--cleaned_audio_path", str(cleaned_audio_path),
            "--cleaned_audio_start_sec", seconds(cleaned_audio_start_sec),
            "--cleaned_audio_duration_sec", seconds(cleaned_audio_duration_sec),
        ]
    if subtitle_lang and subtitle_mode != "none":
        args += ["--subtitle_lang", str(subtitle_lang)]
    _check(scene_export.build_parser(), args)
    return [PYTHON, "-m", "video_audio_cleaner.scene_export", *args]
