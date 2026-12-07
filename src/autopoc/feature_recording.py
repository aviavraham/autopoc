"""Live Playwright capture used by an agent-authored CLI or browser scenario."""

from __future__ import annotations

import codecs
import os
import re
import runpy
import subprocess
import sys
from pathlib import Path
from shlex import join
from typing import TYPE_CHECKING

from autopoc.evidence import sanitize_text

if TYPE_CHECKING:
    from playwright.sync_api import Page

# Remove common terminal escape sequences before showing text in the recording.
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-_])")
_TERMINAL = """<!doctype html><html lang="en"><meta charset="utf-8">
<title>AutoPoC terminal</title><style>
body{background:#111827;color:#e5eef8;margin:0;padding:28px}
pre{font:22px/1.45 monospace;white-space:pre-wrap;overflow-wrap:anywhere;margin:0}
</style><pre id="terminal"></pre></html>"""


class Terminal:
    def __init__(self, page: Page) -> None:
        self.page = page
        page.set_content(_TERMINAL)

    def _show(self, text: str) -> None:
        self.page.evaluate(
            """text => {
                const terminal = document.getElementById('terminal');
                terminal.append(document.createTextNode(text));
                window.scrollTo(0, document.body.scrollHeight);
            }""",
            text,
        )

    def cli(self, argv: list[str], *, expected: str | None = None, stdin: str = "") -> str:
        """Run a CLI with real exit/output assertions and record the sanitized transcript."""
        if len(stdin.encode()) > 4096:
            raise ValueError("CLI input exceeds the feature recording limit")
        command = join(argv)
        if sanitize_text(command) != command:
            raise ValueError("Command contains sensitive data")
        self._show("$ ")
        for character in command:
            self._show(character)
            self.page.wait_for_timeout(16)
        self._show("\n")
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        output = ""
        pending = ""
        with subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        ) as process:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(stdin.encode())
            process.stdin.close()
            while chunk := os.read(process.stdout.fileno(), 4096):
                pending += decoder.decode(chunk)
                if len(output) + len(pending) > 128 * 1024:
                    process.kill()
                    raise ValueError("CLI output exceeded the feature recording limit")
                lines, separator, pending = pending.rpartition("\n")
                if separator:
                    clean = sanitize_text(_ANSI.sub("", lines + separator))
                    output += clean
                    self._show(clean)
                else:
                    pending = lines or pending
            clean = sanitize_text(_ANSI.sub("", pending + decoder.decode(b"", final=True)))
            output += clean
            self._show(clean)
            if process.wait() != 0 or (expected is not None and expected not in output):
                raise ValueError("CLI scenario assertion failed")
        self._show("\n" if not output.endswith("\n") else "")
        self.page.wait_for_timeout(900)
        return output


def record(script: Path, output: Path, kind: str) -> None:
    # Playwright is needed only on the capture path, not for other CLI consumers.
    from playwright.sync_api import sync_playwright

    scenario = runpy.run_path(str(script))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(
                viewport={"width": 1280, "height": 720},
                record_video_dir=output.parent,
                record_video_size={"width": 1280, "height": 720},
            )
            try:
                page = context.new_page()
                video = page.video
                if video is None:
                    raise RuntimeError("Browser recording is unavailable")
                scenario["run"](Terminal(page) if kind == "cli" else page)
                page.wait_for_timeout(1500)
            finally:
                context.close()
            # Preserve only the selected page and only after all assertions pass.
            raw = Path(video.path())
            raw.replace(output)
        finally:
            browser.close()


if __name__ == "__main__":
    record(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
