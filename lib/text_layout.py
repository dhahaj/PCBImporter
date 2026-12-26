"""
Line breaking and placement for Altium text frames (pure Python, no Fusion).

Altium draws a frame ("text box") as one string per line: it wraps words at the
frame's inner width and stacks the lines by their ink, not by the font's cell
height. Everything here is in mm in the text's own frame: origin at the text's
position (the frame's lower-left corner), x to the right, y up.
"""

LINE_GAP = 0.2      # gap between two lines' ink, as a fraction of an "E"'s height


def paragraphs(text):
    """The lines as typed. A break at the very end starts no extra line."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(lines) > 1 and not lines[-1]:
        lines.pop()
    return lines


def inner_margin(margin, w, h):
    """The margin to use inside a w x h frame: Altium ignores one that
    leaves no room for the text."""
    return margin if margin > 0 and w > 2 * margin and h > 2 * margin else 0.0


def _greedy(text, width, measure):
    out = []
    for par in paragraphs(text):
        words = par.split()
        if not words:
            out.append("")
            continue
        # leading spaces indent a paragraph's first line; inner runs of
        # spaces are kept as long as the words stay on one line
        line, rest = "", par.rstrip()
        while rest:
            n = len(rest) - len(rest.lstrip())
            end = n
            while end < len(rest) and not rest[end].isspace():
                end += 1
            token, rest = rest[:end], rest[end:]
            if line.strip() and measure(line + token) > width:
                out.append(line)
                line = token.lstrip()
            else:
                line += token
        out.append(line)
    return out


def wrap(text, width, measure):
    """Lines of text in a frame whose lines may be width wide; measure(s)
    gives a string's width. A word too long for the frame stays whole, and the
    other lines may then get as wide as it is (as Altium does)."""
    lines = _greedy(text, width, measure)
    widest = max([measure(s) for s in lines if s] or [0.0])
    if widest > width:
        lines = _greedy(text, widest + 1e-9, measure)
    return lines


def place(lines, e_height, w, h, margin, justify):
    """[(left ink edge, baseline)] for lines [(ink width, top, bottom)],
    top and bottom being the ink's extent relative to the baseline.

    justify: 1..9 = left top/centre/bottom, centre ..., right ...
    """
    if not lines:
        return []
    margin = inner_margin(margin, w, h)
    col, row = divmod((justify or 3) - 1, 3)
    gap = LINE_GAP * e_height
    heights = [max(top, 0.0) + max(-bottom, 0.0) for _, top, bottom in lines]
    block = sum(heights) + gap * (len(lines) - 1)
    if row == 0:
        y = h - margin
    elif row == 1:
        y = h - margin - max(0.0, (h - 2 * margin - block) / 2)
    else:
        y = margin + block
    out = []
    for (ink_w, top, bottom), lh in zip(lines, heights):
        if col == 0:
            x = margin
        elif col == 1:
            x = (w - ink_w) / 2
        else:
            x = w - margin - ink_w
        out.append((x, y - max(top, 0.0)))
        y -= lh + gap
    return out
