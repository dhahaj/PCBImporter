"""Checks for text_layout (pure Python, no Fusion).

Run: python tests/test_text_layout.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))

import text_layout as tl  # noqa: E402


def near(a, b):
    return abs(a - b) < 1e-9


def main():
    # one unit per character makes the widths easy to read
    wrap = lambda s, w: tl.wrap(s, w, len)
    assert wrap("PIPEDAL STOMP BOX", 8) == ["PIPEDAL", "STOMP", "BOX"]
    assert wrap("PIPEDAL STOMP BOX", 9) == ["PIPEDAL", "STOMP BOX"]
    assert wrap("PIPEDAL STOMP BOX", 17) == ["PIPEDAL STOMP BOX"]
    # typed line breaks stay, one at the very end adds no line
    assert wrap("A\nB C\n", 10) == ["A", "B C"]
    assert wrap("A\r\n\r\nB", 10) == ["A", "", "B"]
    # a word wider than the frame stays whole and lets the others grow to it
    assert wrap("ABCDEFGH IJ KLM", 4) == ["ABCDEFGH", "IJ KLM"]
    # indentation and inner spacing survive, spaces at a break don't
    assert wrap("  A  B   CCCC", 7) == ["  A  B", "CCCC"]
    print("ok  wrap")

    lines = [(6.0, 2.0, 0.0), (4.0, 2.0, -0.5)]     # second line has a descender
    # gap 0.4, block 2 + 0.4 + 2.5 = 4.9
    top = tl.place(lines, 2.0, 10.0, 8.0, 1.0, 1)
    assert near(top[0][0], 1) and near(top[0][1], 5) and near(top[1][1], 2.6), top
    mid = tl.place(lines, 2.0, 10.0, 8.0, 1.0, 5)
    assert near(mid[0][0], 2) and near(mid[1][0], 3) and near(mid[0][1], 7 - 0.55 - 2), mid
    bot = tl.place(lines, 2.0, 10.0, 8.0, 1.0, 9)
    assert near(bot[0][0], 3) and near(bot[1][0], 5) and near(bot[1][1], 1.5), bot
    # a margin that leaves no room is ignored
    assert near(tl.place(lines[:1], 2.0, 10.0, 2.0, 1.0, 3)[0][1], 0)
    print("ok  place")


if __name__ == "__main__":
    main()
