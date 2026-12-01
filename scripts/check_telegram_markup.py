#!/usr/bin/env python3
"""Check Markdown bold for the way the Telegram app parses a paste.

The app renders ``**bold**`` only when the span stands between spaces (or at the
start or end of a line) and only a punctuation mark follows the closing ``**``. A
``**`` glued to a bracket, a parenthesis or a hyphen is shown as raw asterisks, and
the bold runs on into the next span. The same applies to an unpaired ``**``.

Every finding is reported as ``file:line: …``; the exit code is 1 when anything is
flagged, so a pipeline stage can run the check and fix the text until it is clean.
"""

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

STAR_PAIR_RE = re.compile(r"\*\*")
ALLOWED_AFTER = ".,!?:;"
# An emoji-led line is a heading: the digest format puts an emoji only before the
# headline and the subheadings, so the whole line must be `emoji **Heading**`.
EMOJI_LINE_RE = re.compile(r"^[\U0001F000-\U0001FAFF☀-➿]\s*")
HEADING_LINE_RE = re.compile(r"^[\U0001F000-\U0001FAFF☀-➿]\s+\*\*(.+?)\*\*$")


@dataclass(frozen=True)
class Finding:
    path: Path
    line: int
    span: str
    reason: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: {self.reason}: {self.span}"


def markup_runs(text: str) -> list[tuple[int, int]]:
    """Positions of the ``**`` that are markup.

    A ``**`` between two letters or digits is a masked word ("п**дец"), not a marker:
    the Telegram parser leaves it alone, and so does this check.
    """
    runs = []
    for match in STAR_PAIR_RE.finditer(text):
        before = text[match.start() - 1] if match.start() else None
        after = text[match.end()] if match.end() < len(text) else None
        if before is not None and before.isalnum() and after is not None and after.isalnum():
            continue
        runs.append((match.start(), match.end()))
    return runs


def check_line(text: str, number: int, path: Path) -> list[Finding]:
    """The bold spans of one line that the Telegram paste parser will not render."""
    findings = []
    runs = markup_runs(text)

    for opening, closing in zip(runs[0::2], runs[1::2]):
        span = text[opening[0] : closing[1]]
        before = text[opening[0] - 1] if opening[0] else None
        after = text[closing[1]] if closing[1] < len(text) else None

        if before is not None and not before.isspace():
            findings.append(Finding(path, number, span, f"opening `**` glued to {before!r}"))
        if after is not None and after not in ALLOWED_AFTER and not after.isspace():
            findings.append(Finding(path, number, span, f"closing `**` glued to {after!r}"))
        if text[opening[1]].isspace() or text[closing[0] - 1].isspace():
            findings.append(Finding(path, number, span, "spaces inside the bold markers"))

    if len(runs) % 2:
        tail = text[runs[-1][0] :].strip()
        findings.append(Finding(path, number, tail, "unpaired `**`"))

    if EMOJI_LINE_RE.match(text) and not HEADING_LINE_RE.match(text):
        findings.append(
            Finding(path, number, text.strip()[:60], "an emoji-led line must be a bold heading")
        )

    return findings


def check_file(path: Path) -> list[Finding]:
    """Every finding in a file; code fences are skipped, they are not pasted as bold."""
    findings = []
    in_fence = False
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            findings.extend(check_line(line, number, path))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("files", nargs="+", type=Path, help="Markdown files to check")
    args = parser.parse_args(argv)

    findings = []
    for path in args.files:
        if not path.is_file():
            print(f"ERROR: {path} not found", file=sys.stderr)
            return 2
        findings.extend(check_file(path))

    for finding in findings:
        print(finding.render())

    if findings:
        print(f"{len(findings)} markup finding(s)")
        return 1

    print("ok: every bold span stands between spaces")
    return 0


if __name__ == "__main__":
    sys.exit(main())
