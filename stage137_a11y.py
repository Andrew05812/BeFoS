"""Stage 137: read a uiautomator dump the way a screen reader has to.

TalkBack speaks `content-desc`, else `text`, plus the class it got them from. Anything focusable
with neither is a control a blind person can land on and never know is there — that is the defect
this counts. Nothing here claims a phrase was *heard*; it reports what the tree would say.

    python stage137_a11y.py <dump.xml> [title]
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

INTERACTIVE = ("clickable", "long-clickable", "focusable")


def nodes(xml: str) -> list[dict]:
    out = []
    for tag in re.findall(r"<node[^>]*>", xml):
        def attr(name: str) -> str:
            m = re.search(rf'{name}="([^"]*)"', tag)
            return m.group(1) if m else ""

        bounds = re.findall(r"-?\d+", attr("bounds"))
        out.append(
            {
                "text": attr("text").strip(),
                "desc": attr("content-desc").strip(),
                "cls": attr("class").rsplit(".", 1)[-1],
                "rid": attr("resource-id").rsplit(".", 1)[-1],
                "clickable": attr("clickable") == "true",
                "long": attr("long-clickable") == "true",
                "focusable": attr("focusable") == "true",
                "enabled": attr("enabled") == "true",
                "bounds": [int(b) for b in bounds],
            }
        )
    return out


def main() -> None:
    path = Path(sys.argv[1])
    title = sys.argv[2] if len(sys.argv) > 2 else path.name
    rows = nodes(path.read_text(encoding="utf-8"))

    labelled = [n for n in rows if n["text"] or n["desc"]]
    interactive = [n for n in rows if n["clickable"] or n["long"] or n["focusable"]]
    silent = [n for n in interactive if not n["text"] and not n["desc"]]

    def area(b: list[int]) -> int:
        return max(0, b[2] - b[0]) * max(0, b[3] - b[1])

    def overlap(a: list[int], b: list[int]) -> int:
        w = max(0, min(a[2], b[2]) - max(a[0], b[0]))
        h = max(0, min(a[3], b[3]) - max(a[1], b[1]))
        return w * h

    # A wrapper whose labelled child sits inside it is not a blind spot: TalkBack reaches the pair
    # as one target, and a button's own words are smaller than its hit area. What is left is a
    # control nothing on screen can name.
    def covered(n: dict) -> bool:
        x0, y0, x1, y1 = n["bounds"]
        for m in labelled:
            mx = (m["bounds"][0] + m["bounds"][2]) / 2
            my = (m["bounds"][1] + m["bounds"][3]) / 2
            if x0 <= mx <= x1 and y0 <= my <= y1:
                return True
        return False

    blind = [n for n in silent if not covered(n)]
    wrapped = [n for n in silent if covered(n)]

    # A phrase repeated on one screen is read once too often: identical labels on distinct nodes.
    seen: dict[str, int] = {}
    for n in labelled:
        key = n["desc"] or n["text"]
        if key:
            seen[key] = seen.get(key, 0) + 1
    repeated = {k: v for k, v in seen.items() if v > 1 and len(k) > 3}

    print(f"== {title}")
    print(f"   узлов {len(rows)}, читаемых {len(labelled)}, интерактивных {len(interactive)}")
    print(f"   кликабельных-обёрток, подпись внутри: {len(wrapped)}")
    print(f"   интерактивных БЕЗ подписи в радиусе: {len(blind)}")
    for n in blind:
        print(f"     BLIND {n['cls']:26} {n['bounds']}")
    print(f"   повторяющиеся подписи: {len(repeated)}")
    for k, v in sorted(repeated.items(), key=lambda kv: -kv[1])[:6]:
        print(f"     x{v} {k!r}")
    print("   порядок озвучиваемого:")
    for n in rows:
        if n["text"] or n["desc"]:
            label = n["desc"] or n["text"]
            extra = " [tap]" if n["clickable"] or n["focusable"] else ""
            print(f"     - {n['cls']:22} {label[:56]!r}{extra}")


if __name__ == "__main__":
    main()
