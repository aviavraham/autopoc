"""Real Git integration coverage for append-only artifact publication."""

import hashlib
import io
import json
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repository(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    source = tmp_path / "source"
    subprocess.run(["git", "clone", str(remote), str(source)], check=True, capture_output=True)
    git(source, "config", "user.name", "Test")
    git(source, "config", "user.email", "test@example.test")
    (source / "README.md").write_text("source")
    git(source, "add", ".")
    git(source, "commit", "-m", "source")
    git(source, "push", "origin", "HEAD:main")
    return source, remote


def test_pipeline_preserves_all_revisions_and_source_checkout(repository, tmp_path):
    from autopoc.artifacts import publish_artifacts

    source, remote = repository
    (source / "README.md").write_text("uncommitted source")
    (source / "private-untracked").write_text("keep me")
    original = git(source, "status", "--porcelain")
    canonical = tmp_path / "canonical.md"
    canonical.write_text("# Report\nFive passed\n")
    canonical_hash = hashlib.sha256(canonical.read_bytes()).hexdigest()
    publications = []
    for kind in ["plan", "tests", "report", "executive", "blog"]:
        payload = canonical if kind == "report" else tmp_path / f"{kind}.md"
        if kind != "report":
            payload.write_text(kind)
        publications.append(publish_artifacts(source, "run-123", kind, {payload.name: payload}))
    linked = tmp_path / "linked.md"
    linked.write_text(
        canonical.read_text() + "\n<!-- executive-links -->deck<!-- /executive-links -->"
    )
    revised = publish_artifacts(source, "run-123", "report", {"canonical.md": linked})
    for entry in publications + [revised]:
        assert git(
            remote,
            "show",
            f"autopoc-artifacts:{entry['path']}/"
            + ("canonical.md" if entry["kind"] == "report" else entry["kind"] + ".md"),
        )
    assert hashlib.sha256(canonical.read_bytes()).hexdigest() == canonical_hash
    assert git(source, "status", "--porcelain") == original
    assert (source / "private-untracked").read_text() == "keep me"
    assert git(remote, "show", "main:README.md") == "source"
    assert (
        json.loads(git(remote, "show", "autopoc-artifacts:runs/run-123/heads/report.json"))[
            "revision"
        ]
        == revised["revision"]
    )
    assert (
        publish_artifacts(source, "run-123", "report", {"canonical.md": linked})["commit"]
        == revised["commit"]
    )


def test_competing_writers_preserve_every_payload(repository, tmp_path):
    from autopoc.artifacts import publish_artifacts

    source, remote = repository
    payloads = []
    for index in range(4):
        path = tmp_path / f"{index}.md"
        path.write_text(f"writer {index}")
        payloads.append(path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        entries = list(
            pool.map(
                lambda path: publish_artifacts(
                    source, "concurrent", "report", {"report.md": path}, max_attempts=10
                ),
                payloads,
            )
        )
    for index, entry in enumerate(entries):
        assert (
            git(remote, "show", f"autopoc-artifacts:{entry['path']}/report.md") == f"writer {index}"
        )


def zip_bytes(*, compression: int = zipfile.ZIP_DEFLATED, **members: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "name,content",
    [
        ("report.md", b'# Run report\nAPI_KEY="fixture-only-report-value"\n'),
        ("runner.log", b"INFO connected using fixture-only-environment-value\n"),
        ("metrics.log", b"tokens: 914821\n"),
        ("poc_test.py", b'api_token = "fixture-only-hardcoded-value"\n'),
        ("results.json", b'{"stdout":"Authorization: Bearer fixture-only-value"}'),
        (
            "manifest.yaml",
            b'kind: Secret\nstringData:\n  custom: "fixture-only-manifest-value"\n',
        ),
        ("manifest.yaml", b"# API_KEY=fixture-only-comment-value\nkind: ConfigMap\n"),
        ("manifest.yaml", b"kind: Secret\nkind: ConfigMap\nstringData:\n  code: fixture-only\n"),
        (
            "capture.zip",
            zip_bytes(**{"logs/runner.log": b"Authorization: Bearer fixture-only-value\n"}),
        ),
        (
            "render-inputs.zip",
            zip_bytes(**{"evidence.zip": zip_bytes(**{"report.md": b"password=fixture-only\n"})}),
        ),
    ],
    ids=[
        "report",
        "log",
        "numeric-environment-secret",
        "python-literal",
        "json-output",
        "secret-manifest",
        "yaml-comment",
        "yaml-duplicate",
        "zip-log",
        "nested-zip-report",
    ],
)
def test_secret_blocks_entire_publication(repository, tmp_path, monkeypatch, name, content):
    from autopoc import artifacts
    from autopoc.artifacts import ArtifactError, publish_artifacts

    source, remote = repository
    monkeypatch.setenv("AUTOPOC_TEST_TOKEN", "fixture-only-environment-value")
    monkeypatch.setenv("AUTOPOC_NUMERIC_TEST_TOKEN", "914821")
    clean = tmp_path / "clean.md"
    clean.write_text("Five checks passed.\n")
    publish_artifacts(source, "run", "report", {"report.md": clean})
    before = git(remote, "rev-parse", "autopoc-artifacts")

    payload = tmp_path / "private-source"
    payload.write_bytes(content)
    monkeypatch.setattr(artifacts, "_git", lambda *args, **kwargs: pytest.fail("Git was called"))
    with pytest.raises(ArtifactError) as error:
        publish_artifacts(source, "run", "report", {"safe.md": clean, name: payload})
    assert "fixture-only" not in str(error.value)
    assert str(tmp_path) not in str(error.value)
    assert payload.read_bytes() == content
    assert git(remote, "rev-parse", "autopoc-artifacts") == before


@pytest.mark.parametrize(
    "name,content",
    [
        ("capture.zip", b"truncated ZIP"),
        ("capture.zip", zip_bytes(**{"runner.log": b"Ready\n"}) + b"unrecognized trailing data"),
        ("capture.zip", zip_bytes(compression=zipfile.ZIP_BZIP2, **{"runner.log": b"Ready\n"})),
        ("capture.log", b"\x00\xff"),
        ("capture.yaml", b"payload: !!binary Ynl0ZXM=\n"),
    ],
)
def test_uninspectable_payload_blocks_publication(repository, tmp_path, name, content):
    from autopoc.artifacts import ArtifactError, publish_artifacts

    source, remote = repository
    payload = tmp_path / "input"
    payload.write_bytes(content)
    with pytest.raises(ArtifactError):
        publish_artifacts(source, "run", "report", {name: payload})
    assert git(remote, "branch", "--list", "autopoc-artifacts") == ""


def test_clean_zip_and_redacted_report_are_published_byte_for_byte(repository, tmp_path):
    from autopoc.artifacts import publish_artifacts

    source, remote = repository
    report = tmp_path / "report.md"
    report.write_bytes(b"# Run report\nAPI_KEY=[REDACTED]\n")
    bundle = tmp_path / "capture.zip"
    bundle.write_bytes(
        zip_bytes(
            compression=zipfile.ZIP_STORED,
            **{"evidence.zip": zip_bytes(**{"logs/runner.log": b"Readiness passed\n"})},
        )
    )
    script = tmp_path / "poc_test.py"
    script.write_text(
        'import os\ntoken = os.environ.get("MYAPP_TOKEN")\n'
        'headers = {"Authorization": f"Bearer {token}"}\n'
    )
    metrics = tmp_path / "metrics.log"
    metrics.write_text("tokens: n/a\ntokens: 144\n")
    manifest = tmp_path / "deployment.yaml"
    manifest.write_text(
        "kind: Pod\nspec:\n  automountServiceAccountToken: false\n"
        "  volumes:\n  - name: credentials\n    secret:\n      secretName: app-token\n"
    )
    files = {path.name: path for path in (report, bundle, script, metrics, manifest)}
    entry = publish_artifacts(source, "run", "report", files)
    for name, path in files.items():
        published = subprocess.check_output(
            ["git", "-C", str(remote), "show", f"autopoc-artifacts:{entry['path']}/{name}"]
        )
        assert published == path.read_bytes()


def test_remote_errors_never_expose_credentials(repository, tmp_path):
    from autopoc.artifacts import ArtifactError, publish_artifacts

    source, _ = repository
    git(source, "remote", "set-url", "origin", str(tmp_path / "token-super-secret.git"))
    payload = tmp_path / "report.md"
    payload.write_text("safe")
    with pytest.raises(ArtifactError) as error:
        publish_artifacts(source, "run", "report", {"report.md": payload})
    assert "secret" not in str(error.value)
    assert str(tmp_path) not in str(error.value)


@pytest.mark.parametrize(
    "run_id,kind,name",
    [
        ("../escape", "report", "a"),
        ("run", "main", "../a"),
        ("run", "../x", "a"),
        ("run", "report", ".git/config"),
    ],
)
def test_unsafe_paths_fail_before_publication(repository, tmp_path, run_id, kind, name):
    from autopoc.artifacts import ArtifactError, publish_artifacts

    payload = tmp_path / "input"
    payload.write_text("safe")
    with pytest.raises(ArtifactError):
        publish_artifacts(repository[0], run_id, kind, {name: payload})


def test_atomic_heads_and_existing_revision_corruption_fail(repository, tmp_path):
    from autopoc.artifacts import ArtifactError, publish_artifacts

    source, remote = repository
    payload = tmp_path / "canonical.md"
    payload.write_text("original report")
    entry = publish_artifacts(
        source, "run", "report", {"report.md": payload}, head_names=["report", "executive"]
    )
    assert git(remote, "show", "autopoc-artifacts:runs/run/heads/report.json") == git(
        remote, "show", "autopoc-artifacts:runs/run/heads/executive.json"
    )
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", "--branch", "autopoc-artifacts", str(remote), str(other)],
        check=True,
        capture_output=True,
    )
    (other / entry["path"] / "report.md").write_text("tampered")
    git(other, "add", ".")
    git(
        other,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.test",
        "commit",
        "-m",
        "corrupt",
    )
    git(other, "push")
    with pytest.raises(ArtifactError, match="conflicts"):
        publish_artifacts(source, "run", "report", {"report.md": payload})
    assert git(remote, "show", f"autopoc-artifacts:{entry['path']}/report.md") == "tampered"


def test_push_rejection_fails_boundedly_without_changing_remote(repository, tmp_path):
    from autopoc.artifacts import ArtifactError, publish_artifacts

    source, remote = repository
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho token-super-secret >&2\nexit 1\n")
    hook.chmod(0o700)
    payload = tmp_path / "payload"
    payload.write_text("report")
    with pytest.raises(ArtifactError, match="bounded retries") as error:
        publish_artifacts(source, "run", "report", {"report.md": payload}, max_attempts=2)
    assert "secret" not in str(error.value)
    assert git(remote, "branch", "--list", "autopoc-artifacts") == ""


def test_cli_registration_publishes_json_and_sanitizes_failure(repository, tmp_path, capsys):
    import argparse

    from autopoc.artifacts import register_artifact_commands

    parser = argparse.ArgumentParser()
    register_artifact_commands(parser.add_subparsers(required=True))
    payload = tmp_path / "report.md"
    payload.write_text("report")
    args = parser.parse_args(
        [
            "artifact-publish",
            "--repo",
            str(repository[0]),
            "--run-id",
            "run",
            "--kind",
            "report",
            "--file",
            f"report.md={payload}",
        ]
    )
    args.func(args)
    assert json.loads(capsys.readouterr().out)["path"].startswith("runs/run/report/")
    args.file = ["report.md=/nonexistent/token-secret"]
    with pytest.raises(SystemExit) as error:
        args.func(args)
    assert error.value.code == 1
    assert "secret" not in capsys.readouterr().err


def test_legacy_branch_reset_loses_report_and_links(repository, tmp_path):
    """Characterize the old failure: the blog resets history to source HEAD."""
    source, remote = repository
    (source / "poc-report.md").write_text("report with executive link")
    git(source, "checkout", "-B", "autopoc-artifacts")
    git(source, "add", "poc-report.md")
    git(source, "commit", "-m", "report")
    git(source, "push", "origin", "autopoc-artifacts")
    git(source, "checkout", "-")
    assert not (source / "poc-report.md").exists()
    git(source, "checkout", "-B", "autopoc-artifacts")
    (source / "blog.md").write_text("blog")
    git(source, "add", "blog.md")
    git(source, "commit", "-m", "blog")
    git(source, "push", "--force", "origin", "autopoc-artifacts")
    assert "poc-report.md" not in git(remote, "ls-tree", "--name-only", "autopoc-artifacts")
