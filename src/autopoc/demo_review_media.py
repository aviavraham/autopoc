"""Extract viewer evidence from a finished demo without reading its authoring inputs."""

import json
import math
import os
import re
import subprocess
import wave
from pathlib import Path


def _run(args, timeout=300):
    return subprocess.run(args, capture_output=True, check=True, timeout=timeout)


def inspect_video(path):
    info = json.loads(
        _run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_format",
                "-show_streams",
                "-show_chapters",
                "-of",
                "json",
                path,
            ]
        ).stdout
    )
    duration = float(info["format"]["duration"])
    if (
        not math.isfinite(duration)
        or duration <= 0
        or not any(
            s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")
            for s in info["streams"]
        )
    ):
        raise ValueError("No playable video stream")
    audio = any(s["codec_type"] == "audio" for s in info["streams"])
    boundaries = [float(c["start_time"]) for c in info.get("chapters", [])]
    return duration, audio, boundaries


def transcribe(video, directory):
    wav = directory / "audio.wav"
    _run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            video,
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            "-y",
            wav,
        ]
    )
    # A muted export can contain an audio stream consisting entirely of silence.
    with wave.open(str(wav), "rb") as decoded:
        if not any(chunk.strip(b"\0") for chunk in iter(lambda: decoded.readframes(32768), b"")):
            return []
    model = os.getenv("AUTOPOC_WHISPER_MODEL", "/opt/autopoc-whisper/ggml-base.en.bin")
    if not Path(model).is_file():
        raise ValueError("Install the local Whisper model or set AUTOPOC_WHISPER_MODEL")
    prefix = directory / "whisper"
    _run(
        [
            os.getenv("AUTOPOC_WHISPER_CLI", "whisper-cli"),
            "-m",
            model,
            "-f",
            wav,
            "-l",
            "en",
            "-oj",
            "-of",
            prefix,
            "-t",
            "4",
        ],
        timeout=1800,
    )
    rows = json.loads(prefix.with_suffix(".json").read_text())["transcription"]
    segments = [
        {
            "start": row["offsets"]["from"] / 1000,
            "end": row["offsets"]["to"] / 1000,
            "text": row["text"].strip(),
        }
        for row in rows
        if row["text"].strip()
    ]
    if not segments:
        raise ValueError("No intelligible narration was transcribed from the audio track")
    return segments


def sample_times(video, duration, chapters):
    log = _run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-i",
            video,
            "-an",
            "-vf",
            r"scale=320:-2,select=gt(scene\,0.22),showinfo",
            "-vsync",
            "vfr",
            "-f",
            "null",
            "-",
        ]
    ).stderr.decode(errors="replace")
    cuts = [float(t) for t in re.findall(r"\bpts_time:([\d.]+)", log)]
    # Keep both sides of transitions, including the last terminal output before a cut.
    last = max(0, duration - 0.15)
    candidates = {0.0, last, *range(4, math.ceil(duration), 8)}
    for t in [*cuts, *chapters]:
        candidates.update((max(0, t - 0.35), min(last, t + 0.35)))
    times = []
    for t in sorted(candidates):
        if 0 <= t <= last and (not times or t - times[-1] >= 0.3):
            times.append(round(t, 3))
    return times


def frame(video, seconds):
    ffmpeg = ["ffmpeg", "-nostdin", "-v", "error"]
    jpeg = [
        "-map",
        "0:V:0",
        "-frames:v",
        "1",
        "-c:v",
        "mjpeg",
        "-pix_fmt",
        "yuvj420p",
        "-q:v",
        "3",
        "-threads",
        "1",
        "-f",
        "image2pipe",
        "-",
    ]
    data = _run([*ffmpeg, "-ss", str(seconds), "-i", video, *jpeg]).stdout
    if not data:
        # A player holds the last frame until the container ends. Input seeking
        # can return EOF inside that hold, especially in low-frame-rate WebM.
        data = _run(
            [
                *ffmpeg,
                "-i",
                video,
                "-ss",
                str(seconds),
                "-vf",
                f"tpad=stop_mode=clone:stop_duration={seconds + 1}",
                *jpeg,
            ]
        ).stdout
    if not data:
        raise ValueError(f"No decoded frame at {seconds:g}s")
    return data


def contact_sheet(images):
    return subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "image2pipe",
            "-c:v",
            "mjpeg",
            "-i",
            "-",
            "-vf",
            f"scale=512:288:force_original_aspect_ratio=decrease,pad=512:288:(ow-iw)/2:(oh-ih)/2,tile=2x{math.ceil(len(images) / 2)}",
            "-frames:v",
            "1",
            "-c:v",
            "mjpeg",
            "-threads",
            "1",
            "-f",
            "image2pipe",
            "-",
        ],
        input=b"".join(images),
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
