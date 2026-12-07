"""Stage 137: read a uiautomator dump for the things a narrow screen or a large font breaks.

Three failures matter and all three are visible in the node geometry without a screenshot:
a control pushed off the panel, two touch targets landing on each other, and a label whose box
runs into a neighbour's box. Nothing here claims a screen *looks* right — it says the boxes do
not collide, which is the part a dump can prove.

    python stage137_adapt.py <dump.xml> [title] [--screen WxH]
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

SCREEN = (1080, 2280)


def nodes(xml: str) -> list[dict]:
    out = []
    for tag in re.findall(r"<node[^>]*>", xml):
        def attr(name: str) -> str:
            m = re.search(rf'{name}="([^"]*)"', tag)
            return m.group(1) if m else ""

        b = [int(v) for v in re.findall(r"-?\d+", attr("bounds"))]
        if len(b) != 4:
            continue
        out.append(
            {
                "text": attr("text").strip(),
                "desc": attr("content-desc").strip(),
                "cls": attr("class").rsplit(".", 1)[-1],
                "click": attr("clickable") == "true",
                "focus": attr("focusable") == "true",
                "bounds": b,
            }
        )
    return out


def inter(a: list[int], b: list[int]) -> int:
    w = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    h = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return w * h


def size(b: list[int]) -> int:
    return max(0, b[2] - b[0]) * max(0, b[3] - b[1])


def contains(a: list[int], b: list[int]) -> bool:
    return a[0] <= b[0] and a[1] <= b[1] and a[2] >= b[2] and a[3] >= b[3]


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    path = Path(args[0])
    title = args[1] if len(args) > 1 else path.name
    screen = SCREEN
    for a in sys.argv[1:]:
        if a.startswith("--screen"):
            i = sys.argv.index(a)
            w, h = sys.argv[i + 1].split("x")
            screen = (int(w), int(h))

    rows = nodes(path.read_text(encoding="utf-8"))
    off = [n for n in rows if n["bounds"][0] < 0 or n["bounds"][1] < 0
           or n["bounds"][2] > screen[0] or n["bounds"][3] > screen[1]]
    empty = [n for n in rows if size(n["bounds"]) == 0]

    clickable = [n for n in rows if n["click"] or n["focus"]]
    clash = []
    for i, a in enumerate(clickable):
        for b in clickable[i + 1:]:
            ov = inter(a["bounds"], b["bounds"])
            if not ov:
                continue
            if contains(a["bounds"], b["bounds"]) or contains(b["bounds"], a["bounds"]):
                continue  # a target inside its own target is one control, not a collision
            if ov >= 0.3 * min(size(a["bounds"]), size(b["bounds"])):
                clash.append((a, b, ov))

    labelled = [n for n in rows if n["text"] or n["desc"]]
    collide = []
    for i, a in enumerate(labelled):
        for b in labelled[i + 1:]:
            ov = inter(a["bounds"], b["bounds"])
            if ov >= 0.4 * min(size(a["bounds"]), size(b["bounds"])) and not contains(
                a["bounds"], b["bounds"]
            ) and not contains(b["bounds"], a["bounds"]):
                collide.append((a, b))

    print(f"== {title}  [{screen[0]}x{screen[1]} px]")
    print(f"   узлов {len(rows)}; за границами {len(off)}; нулевого размера {len(empty)}")
    for n in off[:8]:
        print(f"     OFF  {n['cls']:16} {n['bounds']} {(n['desc'] or n['text'])[:34]!r}")
    print(f"   перекрытие кликабельных целей: {len(clash)}")
    for a, b, _ in clash[:6]:
        print(f"     TAP-CLASH {a['bounds']} {(a['desc'] or a['text'])[:24]!r}"
              f"  vs  {b['bounds']} {(b['desc'] or b['text'])[:24]!r}")
    print(f"   перекрытие подписей: {len(collide)}")
    for a, b in collide[:6]:
        print(f"     TEXT-CLASH {(a['desc'] or a['text'])[:26]!r} vs {(b['desc'] or b['text'])[:26]!r}")
    if not (off or empty or clash or collide):
        print("   геометрия чистая: ничего не вылезло и не наложилось")


if __name__ == "__main__":
    main()
