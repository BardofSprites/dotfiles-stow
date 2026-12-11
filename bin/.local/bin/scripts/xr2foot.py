#!/usr/bin/env python3
"""Convert Xresources color schemes to foot terminal theme format."""

import re
import sys
import argparse
from pathlib import Path


def parse_xresources(text: str) -> dict:
    colors = {}
    for line in text.splitlines():
        line = line.strip()
        # Skip comments and empty lines
        if not line or line.startswith("!"):
            continue
        # Match lines like: *.colorN: #hex or *.foreground: #hex
        match = re.match(r"^\*\.(\w+):\s*(#[0-9a-fA-F]{3,8})", line)
        if match:
            key, value = match.group(1), match.group(2).lower()
            colors[key] = value
    return colors


def to_foot_theme(colors: dict, alpha: float = 0.95) -> str:
    fg = colors.get("foreground", "#ffffff")
    bg = colors.get("background", "#000000")
    cursor_bg = colors.get("cursorColor", fg)

    lines = ["[colors]", f"alpha={alpha}"]

    # Cursor: format is "cursor_fg cursor_bg" (text color, cursor block color)
    lines.append(f"cursor = {bg} {cursor_bg}")

    lines.append(f"foreground = {fg}")
    lines.append(f"background = {bg}")
    lines.append("")

    # Regular colors (color0–color7)
    for i in range(8):
        val = colors.get(f"color{i}", "#000000")
        lines.append(f"regular{i} = {val}")

    lines.append("")

    # Bright colors (color8–color15), with fallbacks
    # color8 → bright0, color9 → bright1, etc.
    # If color8–15 are missing, fall back to color0–7
    bright_fallbacks = {
        0: bg,   # bright black → background
        7: fg,   # bright white → foreground
    }
    for i in range(8):
        src_key = f"color{i + 8}"
        if src_key in colors:
            val = colors[src_key]
            suffix = ""
        elif i in bright_fallbacks:
            val = bright_fallbacks[i]
            label = "background" if i == 0 else "foreground"
            suffix = f"  # same as {label}"
        else:
            val = colors.get(f"color{i}", "#000000")
            suffix = "  # fallback to regular"
        lines.append(f"bright{i} = {val}{suffix}")

    return "\n".join(lines) + "\n"


def convert(input_path: str, output_path: str | None, alpha: float):
    src = Path(input_path)
    if not src.exists():
        print(f"Error: file not found: {input_path}", file=sys.stderr)
        sys.exit(1)

    colors = parse_xresources(src.read_text())

    if not colors:
        print("Warning: no colors found in input file.", file=sys.stderr)

    result = to_foot_theme(colors, alpha=alpha)

    if output_path:
        Path(output_path).write_text(result)
        print(f"Written to {output_path}")
    else:
        print(result, end="")


def main():
    parser = argparse.ArgumentParser(
        description="Convert an Xresources color scheme to a foot terminal theme."
    )
    parser.add_argument("input", help="Path to the .Xresources file")
    parser.add_argument(
        "-o", "--output", help="Output file path (default: stdout)", default=None
    )
    parser.add_argument(
        "--alpha", type=float, default=0.95, help="Background alpha (default: 0.95)"
    )
    args = parser.parse_args()
    convert(args.input, args.output, args.alpha)


if __name__ == "__main__":
    main()
