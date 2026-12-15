"""Patcher(nudge_comments=True): comments clear cords crossing their left edge."""

import re

from py2pd import Patcher
from py2pd.api import COMMENT_CLEARANCE, IOWIDTH


def comment_x(patch: Patcher, text: str) -> int:
    m = re.search(rf"#X text (\d+) \d+ {re.escape(text)};", str(patch))
    assert m, text
    return int(m.group(1))


def column(nudge: bool) -> Patcher:
    """[bang( at x=20 corded straight down to [print] past a comment at x=20."""
    p = Patcher(font_size=12, nudge_comments=nudge)
    p.link(p.add_msg("bang", x_pos=20, y_pos=20), p.add("print", x_pos=20, y_pos=200))
    p.add_comment("on the cord", x_pos=20, y_pos=100)
    return p


CORD_X = 20 + IOWIDTH // 2


def test_off_by_default():
    assert comment_x(column(False), "on the cord") == 20
    assert Patcher().nudge_comments is False


def test_vertical_cord_moves_comment_right_of_it():
    assert comment_x(column(True), "on the cord") == CORD_X + COMMENT_CLEARANCE


def test_node_positions_unchanged():
    p = column(True)
    str(p)
    assert p.nodes[2].position == (20, 100)


def test_comment_outside_cord_height_stays():
    p = column(True)
    p.add_comment("above", x_pos=20, y_pos=0)
    p.add_comment("below", x_pos=20, y_pos=260)
    assert comment_x(p, "above") == 20
    assert comment_x(p, "below") == 20


def test_cord_through_the_middle_is_ignored():
    p = Patcher(font_size=12, nudge_comments=True)
    p.link(p.add_msg("bang", x_pos=200, y_pos=20), p.add("print", x_pos=200, y_pos=200))
    p.add_comment("a long comment that the cord crosses far from its start", x_pos=20, y_pos=100)
    assert comment_x(p, "a long comment that the cord crosses far from its start") == 20


def test_diagonal_cord_uses_its_x_within_the_comment():
    # cord from x=23 at y~35 to x=403 at y=300; at y 100-114 it runs x 113-133
    p = Patcher(font_size=12, nudge_comments=True)
    src = p.add_msg("bang", x_pos=20, y_pos=20)
    p.link(src, p.add("print", x_pos=400, y_pos=300))
    y0 = 20 + src.dimensions[1]
    x_at = lambda y: CORD_X + (403 - CORD_X) * (y - y0) / (300 - y0)  # noqa: E731
    p.add_comment("near", x_pos=int(x_at(100)), y_pos=100)
    assert comment_x(p, "near") > x_at(100 + 14)


def test_wrapped_comment_height_counts():
    # 130 characters wrap to 3 lines (y 100-142), reaching a cord that starts
    # at y=135, below line 1 (y 100-114)
    p = Patcher(font_size=12, nudge_comments=True)
    src = p.add_msg("bang", x_pos=20, y_pos=110)
    assert 114 < 110 + src.dimensions[1] < 142
    p.link(src, p.add("print", x_pos=20, y_pos=200))
    text = "x" * 130
    p.add_comment(text, x_pos=20, y_pos=100)
    assert comment_x(p, text) == CORD_X + COMMENT_CLEARANCE


def test_recurses_into_subpatches():
    main = Patcher(font_size=12, nudge_comments=True)
    main.add_subpatch("inner", column(False), x_pos=20, y_pos=20)
    assert comment_x(main, "on the cord") == CORD_X + COMMENT_CLEARANCE


def test_right_outlet_cord():
    # [t b b] right outlet sits at the box's right edge
    p = Patcher(font_size=12, nudge_comments=True)
    t = p.add("t b b", x_pos=20, y_pos=20)
    right = 20 + t.dimensions[0] - IOWIDTH + IOWIDTH // 2
    p.link(t, p.add("print", x_pos=right - IOWIDTH // 2, y_pos=200), outlet=1)
    p.add_comment("right", x_pos=right - 2, y_pos=100)
    assert comment_x(p, "right") == right + COMMENT_CLEARANCE
