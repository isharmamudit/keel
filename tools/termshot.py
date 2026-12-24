#!/usr/bin/env python3
"""Render a real keel session as an SVG for the README.

The session is executed, not typed out by hand: every line of output below
the prompt is whatever the engine actually printed when this ran.  A
hand-written transcript drifts out of date silently, and a README whose
examples no longer match the program is worse than one with no examples.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent

# Apple's dark system palette, the same one used across this challenge.
BACKDROP = "#1C1C1E"
SURFACE = "#2C2C2E"
BORDER = "#38383A"
TEXT = "#F5F5F7"
MUTED = "#98989D"
PROMPT = "#0A84FF"
ACCENT = "#30D158"
WARN = "#FF9F0A"

FONT = ("ui-monospace, SFMono-Regular, 'SF Mono', Menlo, Consolas, monospace")
CHAR_W = 8.8
LINE_H = 19
PADDING = 22
TITLEBAR = 38


def run_session(lines: list[str]) -> list[tuple[str, str]]:
    """Feed the statements to the CLI and pair each with its output."""
    workdir = tempfile.mkdtemp(prefix="keel-shot-")
    try:
        path = os.path.join(workdir, "demo.db")
        out: list[tuple[str, str]] = []
        for line in lines:
            result = subprocess.run(
                [sys.executable, "-m", "keel", path, "-c", line],
                cwd=ROOT, capture_output=True, text=True,
            )
            body = (result.stdout or result.stderr).rstrip("\n")
            out.append((line, body))
        return out
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def render(session: list[tuple[str, str]], title: str) -> str:
    rows: list[tuple[str, str]] = []
    for command, output in session:
        rows.append(("prompt", command))
        for line in output.split("\n"):
            rows.append(("output", line))
        rows.append(("blank", ""))
    if rows and rows[-1][0] == "blank":
        rows.pop()

    widest = max((len(text) for _kind, text in rows), default=40)
    width = int(max(560, widest * CHAR_W + PADDING * 2 + 14))
    height = int(TITLEBAR + PADDING * 2 + len(rows) * LINE_H)

    svg = io.StringIO()
    svg.write(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="{escape(FONT)}" font-size="13">'
    )
    svg.write(f'<rect width="{width}" height="{height}" rx="12" fill="{BACKDROP}"/>')
    svg.write(
        f'<path d="M0 12a12 12 0 0 1 12-12h{width - 24}a12 12 0 0 1 12 12v{TITLEBAR - 12}H0z" '
        f'fill="{SURFACE}"/>'
    )
    svg.write(f'<line x1="0" y1="{TITLEBAR}" x2="{width}" y2="{TITLEBAR}" stroke="{BORDER}"/>')
    for index, colour in enumerate(("#FF5F57", "#FEBC2E", "#28C840")):
        svg.write(f'<circle cx="{20 + index * 18}" cy="{TITLEBAR / 2}" r="5.5" fill="{colour}"/>')
    svg.write(
        f'<text x="{width / 2}" y="{TITLEBAR / 2 + 4}" fill="{MUTED}" font-size="12" '
        f'text-anchor="middle">{escape(title)}</text>'
    )

    y = TITLEBAR + PADDING + 12
    for kind, text in rows:
        if kind == "blank":
            y += LINE_H
            continue
        if kind == "prompt":
            svg.write(
                f'<text x="{PADDING}" y="{y}" fill="{PROMPT}">$</text>'
                f'<text x="{PADDING + CHAR_W * 2}" y="{y}" fill="{TEXT}">'
                f'{escape(text)}</text>'
            )
        else:
            colour = MUTED
            stripped = text.strip()
            if stripped.startswith("-") and set(stripped) <= {"-", " "}:
                colour = "#48484A"
            elif stripped.startswith(("primary key", "index lookup", "full scan")):
                colour = ACCENT
            elif stripped.startswith("error") or "^" in stripped and len(stripped) < 4:
                colour = WARN
            svg.write(f'<text x="{PADDING}" y="{y}" fill="{colour}" '
                      f'xml:space="preserve">{escape(text)}</text>')
        y += LINE_H
    svg.write("</svg>")
    return svg.getvalue()


SESSIONS = {
    "session": ("keel - a SQL session", [
        "CREATE TABLE crew (id INTEGER PRIMARY KEY, name TEXT NOT NULL, ship TEXT, years INTEGER)",
        "INSERT INTO crew (name,ship,years) VALUES ('ada','Beagle',7),('grace','Endeavour',12),('alan','Beagle',3)",
        "SELECT name, ship FROM crew ORDER BY years DESC",
        "SELECT COUNT(*), MAX(years) FROM crew WHERE ship = 'Beagle'",
        "UPDATE crew SET years = years + 1 WHERE ship = 'Beagle'",
        "SELECT name, years FROM crew ORDER BY name",
    ]),
    "plan": ("keel - what the planner chose", [
        "CREATE TABLE crew (id INTEGER PRIMARY KEY, ship TEXT, years INTEGER)",
        "INSERT INTO crew (id,ship,years) VALUES (1,'Beagle',7),(2,'Endeavour',12)",
        "EXPLAIN SELECT * FROM crew WHERE id = 2",
        "EXPLAIN SELECT * FROM crew WHERE id >= 2",
        "EXPLAIN SELECT * FROM crew WHERE ship = 'Beagle'",
        "CREATE INDEX crew_ship ON crew (ship)",
        "EXPLAIN SELECT * FROM crew WHERE ship = 'Beagle'",
    ]),
}


def main() -> int:
    target = ROOT / "docs"
    target.mkdir(exist_ok=True)
    for name, (title, lines) in SESSIONS.items():
        session = run_session(lines)
        for command, output in session:
            if "Traceback" in output:
                print(f"FAIL {name}: {command!r} failed:\n{output}", file=sys.stderr)
                return 1
        path = target / f"{name}.svg"
        path.write_text(render(session, title))
        print(f"wrote {path.relative_to(ROOT)}  ({path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
