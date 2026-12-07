"""Feature footage must follow the passing execution and link a durable artifact."""

import hashlib
import json
from pathlib import Path

import pytest

from autopoc.feature_demo import link_report, tests_passed as demo_eligible
from autopoc.executive_inputs import seal_inputs, verify_inputs
from tests.test_executive_inputs import inputs


def passing_state() -> dict:
    return {
        "project": {"run_id": "run-1"},
        "apply": {"status": "completed", "namespace": "poc-demo"},
        "poc_execute": {
            "execution_id": "exec-1",
            "capture_status": "completed",
            "test_exit_code": 0,
            "results": [{"scenario_name": "feature", "status": "pass"}],
        },
    }


@pytest.mark.parametrize("outcome", ["pass", "fail", "error", "skip", ""])
def test_only_completed_all_pass_run_is_eligible(outcome):
    state = passing_state()
    state["poc_execute"]["results"].append({"scenario_name": "second", "status": outcome})
    assert demo_eligible(state) is (outcome == "pass")
    state["poc_execute"]["capture_status"] = "incomplete"
    assert not demo_eligible(state)


def test_report_preserves_text_and_links_only_this_execution(tmp_path):
    state = passing_state()
    video_url = "https://drive.google.com/file/d/example/view"
    state["feature_demo"] = {
        "status": "published",
        "run_id": "run-1",
        "execution_id": "exec-1",
        "title": "OpenShell sandbox command output",
        "url": video_url,
    }
    report = tmp_path / "poc-report.md"
    report.write_text("# PoC report\n\nOriginal report.\n")
    link_report(report, state)
    link_report(report, state)
    assert report.read_text().startswith("# PoC report\n\nOriginal report.")
    assert report.read_text().count(video_url) == 1

    state["poc_execute"]["execution_id"] = "exec-2"
    link_report(report, state)
    assert video_url not in report.read_text()


def test_report_rejects_unsafe_or_unpublished_links(tmp_path):
    state = passing_state()
    state["feature_demo"] = {
        "status": "published",
        "run_id": "run-1",
        "execution_id": "exec-1",
        "title": "OpenShell",
        "url": "https://drive.google.com.evil.test/file/d/example/view",
    }
    report = tmp_path / "poc-report.md"
    report.write_text("# PoC report\n")
    link_report(report, state)
    assert "evil.test" not in report.read_text()


def test_sealed_clip_is_bound_to_review(tmp_path):
    evidence, narrative, review = inputs(tmp_path)
    clip = Path("tests/fixtures/executive-story/delayed-capture.webm")
    params = {
        "renderer_image": "quay.io/org/image@sha256:" + "b" * 64,
        "feature_demo_path": clip,
    }
    with pytest.raises(ValueError, match="review"):
        seal_inputs(evidence, narrative, review, tmp_path / "sealed", **params)

    reviewed = json.loads(review.read_text())
    reviewed["feature_demo_sha256"] = hashlib.sha256(clip.read_bytes()).hexdigest()
    review.write_text(json.dumps(reviewed))
    archive = seal_inputs(evidence, narrative, review, tmp_path / "sealed", **params)
    assert verify_inputs(archive)["feature_demo_sha256"] == reviewed["feature_demo_sha256"]


def test_cli_records_real_output_and_rejects_wrong_result(tmp_path, monkeypatch):
    from autopoc.feature_recording import Terminal

    class Page:
        def __init__(self):
            self.displayed = []

        def set_content(self, html):
            pass

        def evaluate(self, expression, value):
            self.displayed.append(value)

        def wait_for_timeout(self, delay):
            pass

    monkeypatch.chdir(tmp_path)
    page = Page()
    terminal = Terminal(page)
    terminal.cli(["/bin/sh", "-c", "printf 'verified result\\n' > result.txt"])
    assert (tmp_path / "result.txt").read_text() == "verified result\n"
    assert terminal.cli(["cat", "result.txt"], expected="verified result") == "verified result\n"
    assert "".join(page.displayed).endswith("$ cat result.txt\nverified result\n")
    with pytest.raises(ValueError, match="assertion failed"):
        terminal.cli(["cat", "result.txt"], expected="wrong result")


def test_appended_video_retains_narration_and_captions(tmp_path):
    import shutil
    import subprocess

    from autopoc.executive_render import feature_demo_command

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are needed")
    encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True)
    if "libx264" not in encoders:
        pytest.skip("The renderer's libx264 encoder is needed")

    slides, output = tmp_path / "slides.mp4", tmp_path / "joined.mp4"
    subtitles = tmp_path / "captions.srt"
    subtitles.write_text("1\n00:00:00,000 --> 00:00:00,900\nOriginal caption\n")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=640x360:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-i",
            str(subtitles),
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-c:s",
            "mov_text",
            str(slides),
        ],
        check=True,
        timeout=30,
    )
    clip = Path("tests/fixtures/executive-story/delayed-capture.webm")
    subprocess.run(feature_demo_command(slides, clip, output), check=True, timeout=60)
    info = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(output)],
            timeout=10,
        )
    )
    codecs = {stream["codec_name"] for stream in info["streams"]}
    assert codecs == {"h264", "aac", "mov_text"}
    assert float(info["format"]["duration"]) > 2
    captions = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(output), "-map", "0:s:0", "-f", "srt", "-"],
        text=True,
        timeout=10,
    )
    assert "Original caption" in captions


def test_verified_publication_reuses_reserved_artifact(tmp_path, monkeypatch):
    from autopoc.feature_demo import publish
    from autopoc.tools import google_drive_tools

    clip = tmp_path / "feature-demo.webm"
    clip.write_bytes(b"test upload body")
    credentials = tmp_path / "credentials.json"
    credentials.write_text("{}")
    monkeypatch.setenv("AUTOPOC_SHEET_CREDENTIALS", str(credentials))
    monkeypatch.setenv("AUTOPOC_EXECUTIVE_FOLDER_ID", "artifact-folder")
    state_path = tmp_path / "state.json"
    state = passing_state()
    digest = hashlib.sha256(clip.read_bytes()).hexdigest()
    state["feature_demo"] = {
        "status": "captured",
        "run_id": "run-1",
        "execution_id": "exec-1",
        "path": str(clip),
        "sha256": digest,
        "title": "Feature demo",
    }

    class Drive:
        attempts = 0

        def allocate_file_id(self):
            assert self.attempts == 0
            return "reserved-video-id"

        def upload_file_once(self, path, file_id, folder):
            assert json.loads(state_path.read_text())["feature_demo"]["drive_id"] == file_id
            assert Path(path).read_bytes() == b"test upload body"
            assert folder == "artifact-folder"
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("Connection closed before receipt")
            return {"file_id": file_id, "sha256": digest}

    drive = Drive()
    monkeypatch.setattr(google_drive_tools, "create_google_drive_service", lambda _: drive)
    with pytest.raises(ValueError, match="reviewed recording"):
        publish(state_path, state, "wrong-hash")
    with pytest.raises(OSError, match="before receipt"):
        publish(state_path, state, digest)
    result = publish(state_path, json.loads(state_path.read_text()), digest)
    assert result["status"] == "published"
    assert result["url"] == "https://drive.google.com/file/d/reserved-video-id/view"


def test_interrupted_capture_is_reconciled_without_replaying(tmp_path):
    import argparse

    from autopoc.feature_demo import capture

    state_path = tmp_path / "state.json"
    state = passing_state()
    state["feature_demo"] = {"status": "in_progress", "run_id": "run-1", "execution_id": "exec-1"}
    # No script or cluster is needed when claiming the abandoned capture.
    result = capture(state_path, state, argparse.Namespace())
    assert result["status"] == "failed"
    assert json.loads(state_path.read_text())["feature_demo"] == result
    assert capture(state_path, state, argparse.Namespace()) == result
