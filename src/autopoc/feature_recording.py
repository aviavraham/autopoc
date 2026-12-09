"""Live Playwright capture used by an agent-authored CLI or browser scenario."""

from __future__ import annotations

import codecs
import json
import os
import re
import runpy
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from shlex import join
from typing import TYPE_CHECKING

from autopoc.evidence import sanitize_text
from autopoc.feature_demo import short_plain_text

if TYPE_CHECKING:
    from playwright.sync_api import Page

INTRO_MS, CHAPTER_MS, STEP_DONE_MS, OUTRO_MS = 3500, 2500, 1200, 4000
# Remove common terminal escape sequences before showing text in the recording.
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-_])")
_TERMINAL = """<!doctype html><html lang="en"><meta charset="utf-8">
<title>AutoPoC terminal</title><style>
body{background:#0b1220;color:#e5eef8;margin:0;font:22px/1.45 monospace}
header{display:flex;gap:18px;align-items:center;padding:14px 28px;background:#151f33;
font:600 20px/1.3 sans-serif}header:empty{display:none}
#step{color:#9fb3c8}#use{flex:1}
#tag{background:#ee0000;color:#fff;border-radius:999px;padding:4px 14px;font-size:16px}
pre{font:inherit;white-space:pre-wrap;overflow-wrap:anywhere;margin:0;padding:24px 28px 140px}
.prompt{color:#7ee787}.command{color:#ffd866}
</style><header id="bar"></header><pre id="terminal"></pre></html>"""
# Cards are built with DOM APIs and textContent so storyboard text is never
# parsed as HTML, and a project's markup cannot alter them.
_SHOW_CARD = """([kicker, title, lines, footer, prominent]) => {
  document.getElementById('autopoc-caption')?.remove();
  const card = document.createElement('div');
  card.id = 'autopoc-card';
  Object.assign(card.style, {position: 'fixed', inset: '0', zIndex: '2147483647',
    display: 'flex', flexDirection: 'column', justifyContent: 'center',
    padding: '0 96px', background: 'linear-gradient(135deg, #0b1220, #1f2a44)',
    color: '#ffffff'});
  const add = (text, style) => {
    const line = document.createElement('div');
    line.textContent = text;
    Object.assign(line.style, style);
    card.append(line);
  };
  add(kicker, {color: '#ff6b6b', font: '600 24px/1.3 sans-serif',
    letterSpacing: '0.08em', textTransform: 'uppercase'});
  add(title, {font: '700 56px/1.15 sans-serif', margin: '18px 0 28px'});
  for (const line of lines) add(line, {font: '28px/1.5 sans-serif', color: '#c9d6e3'});
  add(footer, prominent
    ? {font: '600 32px/1.35 sans-serif', marginTop: '36px', paddingLeft: '20px',
       borderLeft: '6px solid #ee0000'}
    : {font: '20px/1.4 sans-serif', marginTop: '36px', color: '#8aa0b6'});
  (document.body || document.documentElement).append(card);
}"""
# A lower-third caption explains each step in plain language and turns green
# only after the step's own checks pass.
_CAPTION = """([text, done]) => {
  let box = document.getElementById('autopoc-caption');
  if (!box) {
    box = document.createElement('div');
    box.id = 'autopoc-caption';
    Object.assign(box.style, {position: 'fixed', left: '50%', bottom: '40px',
      transform: 'translateX(-50%)', zIndex: '2147483646', width: 'max-content',
      maxWidth: '1100px',
      padding: '14px 28px', borderRadius: '12px', background: 'rgba(11, 18, 32, 0.92)',
      font: '600 30px/1.3 sans-serif', boxShadow: '0 8px 24px rgba(0, 0, 0, 0.4)'});
    (document.body || document.documentElement).append(box);
  }
  box.textContent = (done ? '\u2713 ' : '\u25b6 ') + text;
  box.style.color = done ? '#7ee787' : '#ffffff';
  box.style.border = '2px solid ' + (done ? '#2ea043' : '#ee0000');
}"""
_HIDE_CARD = "() => document.getElementById('autopoc-card')?.remove()"


class Recorder:
    """Shows the validated storyboard on camera and keeps a clip-relative timeline.

    UI scenarios receive this object and drive ``recorder.page`` directly.
    """

    def __init__(self, page: Page, story: dict, origin: float) -> None:
        self.page = page
        self.story = story
        self.origin = origin
        self.timeline: list[dict] = []
        self._next = 0
        self._in_step = False

    def _now(self) -> float:
        return round(time.monotonic() - self.origin, 2)

    def _card(
        self,
        event: dict,
        kicker: str,
        title: str,
        lines: list[str],
        footer: str,
        delay: int,
        *,
        prominent: bool = False,
    ) -> None:
        event["at"] = self._now()
        self.page.evaluate(_SHOW_CARD, [kicker, title, lines, footer, prominent])
        self.page.wait_for_timeout(delay)
        event["end"] = self._now()
        self.timeline.append(event)

    def intro(self) -> None:
        story = self.story
        count = len(story["chapters"])
        lines = [f"Challenge: {story['problem']}", f"Solution: {story['pitch']}"]
        footer = (
            f"{count} use case{'s' * (count > 1)}, each verified by a passing test on OpenShift"
        )
        self._card({"event": "intro"}, "AutoPoC live demo", story["title"], lines, footer, INTRO_MS)
        self.page.evaluate(_HIDE_CARD)

    def chapter(self, chapter_id: str) -> None:
        """Introduce the next storyboard use case before the scenario performs it."""
        chapters = self.story["chapters"]
        if self._next >= len(chapters) or chapters[self._next]["id"] != chapter_id:
            raise ValueError("Scenario chapters must follow the storyboard order")
        chapter = chapters[self._next]
        self._next += 1
        self._card(
            {"event": "chapter", "id": chapter_id},
            f"Use case {self._next} of {len(chapters)} · {chapter['capability']}",
            chapter["title"],
            [chapter["value"]],
            f"Evidence: automated test {chapter['scenario']} passed on OpenShift",
            CHAPTER_MS,
        )
        self._entered(chapter)
        self.page.evaluate(_HIDE_CARD)

    def _entered(self, chapter: dict) -> None:
        """Hook for recorders that show the active use case outside the card."""

    @contextmanager
    def step(self, caption: str) -> Iterator[None]:
        """Explain one step on screen and mark it done only after its checks pass."""
        if not self._next:
            raise ValueError("Start a storyboard chapter before its first step")
        if self._in_step or not short_plain_text(caption, 80):
            raise ValueError("Step captions must be short plain text and not nested")
        event = {"event": "step", "at": self._now(), "text": caption}
        self.page.evaluate(_CAPTION, [caption, False])
        self._in_step = True
        try:
            yield
        finally:
            self._in_step = False
        self.page.evaluate(_CAPTION, [caption, True])
        event["end"] = self._now()
        self.timeline.append(event)
        # Hold the green check long enough for viewers to register the outcome.
        self.page.wait_for_timeout(STEP_DONE_MS)

    def outro(self) -> None:
        chapters = self.story["chapters"]
        if self._next != len(chapters):
            raise ValueError("Scenario skipped storyboard chapters")
        lines = [f"✓ {chapter['title']}" for chapter in chapters]
        lines.append(f"All {self.story['passed']} automated test scenarios passed")
        # The final card stays on screen so the clip ends on the verified outcome.
        self._card(
            {"event": "outro"},
            "Verified on OpenShift",
            self.story["title"],
            lines,
            self.story["takeaway"],
            OUTRO_MS,
            prominent=True,
        )


class Terminal(Recorder):
    def __init__(self, page: Page, story: dict, origin: float) -> None:
        super().__init__(page, story, origin)
        page.set_content(_TERMINAL)

    def _show(self, text: str, style: str = "") -> None:
        self.page.evaluate(
            """([text, style]) => {
                const terminal = document.getElementById('terminal');
                const node = document.createElement('span');
                node.className = style;
                node.textContent = text;
                terminal.append(node);
                window.scrollTo(0, document.body.scrollHeight);
            }""",
            [text, style],
        )

    def _entered(self, chapter: dict) -> None:
        # Each use case starts on a clean screen under a persistent chapter header.
        self.page.evaluate(
            """([step, title, tag]) => {
                const bar = document.getElementById('bar');
                bar.replaceChildren(...[['step', step], ['use', title], ['tag', tag]].map(
                    ([id, text]) => Object.assign(document.createElement('span'),
                        {id, textContent: text})));
                document.getElementById('terminal').replaceChildren();
            }""",
            [
                f"{self._next}/{len(self.story['chapters'])}",
                chapter["title"],
                chapter["capability"],
            ],
        )

    def cli(
        self,
        argv: list[str],
        *,
        caption: str | None = None,
        expected: str | None = None,
        stdin: str = "",
    ) -> str:
        """Run a CLI under a plain-language caption with real exit/output assertions.

        Omit the caption only inside ``step()``, when the scenario checks the
        returned output before the step is marked done.
        """
        if caption is None:
            if not self._in_step:
                raise ValueError("Every CLI command needs a caption or an enclosing step")
            return self._run(argv, expected, stdin)
        with self.step(caption):
            return self._run(argv, expected, stdin)

    def _run(self, argv: list[str], expected: str | None, stdin: str) -> str:
        if len(stdin.encode()) > 4096:
            raise ValueError("CLI input exceeds the feature recording limit")
        command = join(argv)
        if sanitize_text(command) != command:
            raise ValueError("Command contains sensitive data")
        event = {"event": "command", "at": self._now(), "command": command}
        self._show("$ ", "prompt")
        for character in command:
            self._show(character, "command")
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
        event["end"] = self._now()
        self.timeline.append(event)
        return output


def record(script: Path, output: Path, kind: str, story_path: Path) -> None:
    # Playwright is needed only on the capture path, not for other CLI consumers.
    from playwright.sync_api import sync_playwright

    story = json.loads(story_path.read_text())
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
                # ponytail: recording starts with the page, so this origin can trail
                # the first frame by tens of milliseconds; fine for narration cues.
                origin = time.monotonic()
                video = page.video
                if video is None:
                    raise RuntimeError("Browser recording is unavailable")
                recorder = (Terminal if kind == "cli" else Recorder)(page, story, origin)
                recorder.intro()
                scenario["run"](recorder)
                recorder.outro()
                page.wait_for_timeout(1500)
            finally:
                context.close()
            # Preserve only the selected page and only after all assertions pass.
            raw = Path(video.path())
            raw.replace(output)
            output.with_name("timeline.json").write_text(json.dumps(recorder.timeline))
        finally:
            browser.close()


if __name__ == "__main__":
    record(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]))
