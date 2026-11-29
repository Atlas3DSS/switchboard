#!/usr/bin/env python3
"""Render the README diagrams in this folder to PNG files in docs/media/.

  python3 docs/media/src/render.py            all pages
  python3 docs/media/src/render.py guide_     only pages whose name contains the argument

Needs a headless Chromium: CHROME=/path/to/chrome, or a Playwright download (`npx playwright install chromium`).
The pages use the system fonts Noto Serif, Noto Sans and Noto Sans Mono; without them the layout shifts.
"""
import glob
import os
import subprocess
import sys

SRC = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.dirname(SRC)

# name: (CSS width, CSS height, device scale). Output pixels are width x height x scale, and each page's <body>
# is fixed to the same CSS size, so a page that grows must have its height changed here and in its stylesheet.
PAGES = {
    "why_switchboard": (1168, 1594, 2),
    "guide_setup_first_agents": (2790, 1655, 1),
    "guide_messaging_context_memory": (2790, 1655, 1),
    "guide_compute_queue_fleet": (2790, 1655, 1),
    "guide_unattended_and_phone": (2790, 1655, 1),
}


def chrome():
    if os.environ.get("CHROME"):
        return os.environ["CHROME"]
    cache = os.path.expanduser("~/.cache/ms-playwright")
    found = sorted(glob.glob(os.path.join(cache, "chromium_headless_shell-*", "chrome-headless-shell-linux64",
                                          "chrome-headless-shell")))
    if not found:
        sys.exit("no headless Chromium found: set CHROME or run `npx playwright install chromium`")
    return found[-1]


def main():
    want = sys.argv[1] if len(sys.argv) > 1 else ""
    binary = chrome()
    for name, (width, height, scale) in PAGES.items():
        if want not in name:
            continue
        out = os.path.join(OUT, name + ".png")
        subprocess.run([binary, "--no-sandbox", "--hide-scrollbars", f"--window-size={width},{height}",
                        f"--force-device-scale-factor={scale}", f"--screenshot={out}",
                        "file://" + os.path.join(SRC, name + ".html")],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"{out}  {width * scale}x{height * scale}")


if __name__ == "__main__":
    main()
