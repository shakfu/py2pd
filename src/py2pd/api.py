from collections import deque
import copy
from dataclasses import dataclass
import math
from pathlib import Path
import re
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)
import warnings

# The builder writes the same number format as the AST serializer, so it uses
# the same helper. ast imports api only lazily, so this direction does not cycle.
from .ast import PdCoords, PdDeclare, _fmt_num

# Layout constants (pixels)
ROW_HEIGHT = 25
COLUMN_WIDTH = 50
DEFAULT_MARGIN = 25

# Text display constants
TEXT_WRAP_WIDTH = 60
CHAR_WIDTH = 6
MIN_ELEMENT_WIDTH = 50
ELEMENT_PADDING = 20
LINE_HEIGHT = 15
ELEMENT_BASE_HEIGHT = 10

# Default floatatom dimensions
FLOATATOM_WIDTH = 50
FLOATATOM_HEIGHT = 25

# Default main-canvas geometry written on the "#N canvas" line
CANVAS_X = 0
CANVAS_Y = 50
CANVAS_WIDTH = 1000
CANVAS_HEIGHT = 600
CANVAS_FONT_SIZE = 10


class PdConnectionError(ValueError):
    """Raised when connection arguments are invalid."""

    pass


class NodeNotFoundError(ValueError):
    """Raised when a node is not found in the patch."""

    pass


class InvalidConnectionError(ValueError):
    """Raised when a connection references an invalid inlet or outlet index."""

    pass


class CycleWarning(UserWarning):
    """Warning raised when a connection cycle is detected."""

    pass


class SubpatchIOOrderWarning(UserWarning):
    """A subpatch's inlet or outlet order will not match creation order."""

    pass


class PdConnectionWarning(UserWarning):
    """Warning raised for an out-of-range connection when validation is advisory.

    Issued by ``link()`` when the patch was created with ``validate_links=False``
    -- the connection is still recorded, since the object registry's counts are
    incomplete and PureData may well accept it.
    """

    pass


_IO_KINDS = (("inlet", ("inlet", "inlet~")), ("outlet", ("outlet", "outlet~")))


def _subpatch_io_nodes(src: "Patcher", names: Tuple[str, str]) -> List["Obj"]:
    """The inlet or outlet objects of *src*, in creation order."""
    return [
        n
        for n in src.nodes
        if isinstance(n, Obj) and n.parameters["text"].split()[:1] in ([names[0]], [names[1]])
    ]


def _order_subpatch_io(src: "Patcher") -> None:
    """Spread a subpatch's inlet and outlet objects so PureData orders them by creation.

    PureData derives a subpatch's inlet and outlet order from the x position of
    the ``inlet`` / ``outlet`` objects, breaking a tie in reverse file order.
    The default layout stacks every node at one x, so two inlets created in
    order reach the parent reversed -- a patch that loads without complaint and
    is wired backwards.

    Only a tie is repaired, and only among objects the caller never positioned:
    distinct positions already give an unambiguous order, and an explicit
    ``x_pos`` is a decision to respect. Repositioning is by creation order, so
    ``link(..., inlet=n)`` means the n-th ``inlet`` object created.
    """
    for _, names in _IO_KINDS:
        nodes = _subpatch_io_nodes(src, names)
        if len(nodes) < 2:
            continue
        xs = [n.parameters["x_pos"] for n in nodes]
        if len(set(xs)) == len(xs):
            continue  # already unambiguous
        if any(id(n) in src._explicit_x for n in nodes):
            continue  # the caller placed at least one; leave the layout alone
        base = min(xs)
        for i, node in enumerate(nodes):
            node.parameters["x_pos"] = base + i * SUBPATCH_IO_SPACING


def _signal_ports(io_objects: Sequence[Tuple[int, bool]]) -> FrozenSet[int]:
    """The ports, as the parent numbers them, of the inlet or outlet objects that
    are ``~`` objects.

    *io_objects* holds ``(x, is_signal)`` per ``inlet``/``outlet`` object in file
    order. PureData numbers ports by x and breaks a tie in reverse file order.
    """
    order = sorted(range(len(io_objects)), key=lambda i: (io_objects[i][0], -i))
    return frozenset(port for port, i in enumerate(order) if io_objects[i][1])


def _subpatch_signal_ports(src: "Patcher") -> Tuple[FrozenSet[int], FrozenSet[int]]:
    """The parent-side inlets and outlets of *src* that carry a signal."""
    inlets, outlets = (
        _signal_ports(
            [
                (n.parameters["x_pos"], n.parameters["text"].split()[0] == names[1])
                for n in _subpatch_io_nodes(src, names)
            ]
        )
        for _, names in _IO_KINDS
    )
    return inlets, outlets


def _warn_on_ambiguous_subpatch_io(src: "Patcher", name: str) -> None:
    """Warn when a subpatch's inlet or outlet order will not match creation order.

    PureData orders a subpatch's inlets and outlets by the x position of the
    ``inlet`` / ``outlet`` objects inside it, and breaks a tie in reverse file
    order. The default layout stacks every node at the same x, so two inlets
    created in order arrive at the parent reversed -- a patch that loads
    without complaint and is wired wrong.
    """
    for kind, names in _IO_KINDS:
        xs = [n.parameters["x_pos"] for n in _subpatch_io_nodes(src, names)]
        if len(xs) > 1 and len(set(xs)) != len(xs):
            warnings.warn(
                f"subpatch {name!r} has {len(xs)} {kind}s sharing an x position; "
                f"PureData orders them by x and will not use creation order. "
                f"Give each {kind} a distinct x_pos to fix the order.",
                SubpatchIOOrderWarning,
                stacklevel=3,
            )


def escape(text: str) -> str:
    """Escape special characters for PureData format."""
    save = re.sub(r"\\", r"\\\\", text)
    # Absorb whitespace already flanking the separator: PureData puts one space
    # between atoms, and "0, 1 10" would otherwise gain a second one.
    save = re.sub(r"[ \t]*;[ \t]*", r" \; ", save)
    save = re.sub(r"[ \t]*,[ \t]*", r" \, ", save)
    save = re.sub(r"\$(?=[0-9])", r"\$", save)
    return save


def unescape(text: str) -> str:
    """Convert PureData-escaped text into the text PureData displays.

    Escaped semicolons become newlines, escaped commas become commas and
    escaped dollar signs become plain dollar signs -- matching how PureData
    lays a message or comment out on screen.

    This is a display transform, **not** the inverse of :func:`escape`. Two
    differences matter if you were hoping to round-trip through it:

    - ``escape`` turns a semicolon into an escaped one; ``unescape`` turns that
      into a newline, because that is where PureData breaks the line.
    - ``escape`` doubles a backslash; ``unescape`` leaves it doubled.

    Use it to render text for a human. To recover the exact source text, keep
    the escaped form (see the ``escaped`` argument on :class:`Obj`,
    :class:`Msg` and :class:`Comment`).

    Parameters
    ----------
    text : str
        PureData-escaped text

    Returns
    -------
    str
        Text as PureData would display it

    Examples
    --------
    >>> unescape(escape('a, b'))
    'a, b'
    >>> unescape(escape('one; two'))
    'one\ntwo'
    """
    disp = re.sub(r" (?<!\\)\\; ", "\n", text)
    disp = re.sub(r" (?<!\\)\\, ", ",", disp)
    disp = re.sub(r"(?<!\\)\\\$", "$", disp)
    lines = [line.strip() for line in disp.split("\n")]
    return "\n".join(lines)


def get_display_lines(text: str) -> List[str]:
    """Split text into display lines, wrapping at TEXT_WRAP_WIDTH characters."""
    display_text = unescape(text)
    lines: List[str] = []
    # Regex matches up to TEXT_WRAP_WIDTH chars ending at whitespace or end,
    # or exactly TEXT_WRAP_WIDTH chars if no break point found
    wrap_pattern = rf"[ ]*(?:.{{1,{TEXT_WRAP_WIDTH}}}(?:\s|$)|.{{{TEXT_WRAP_WIDTH}}})"
    for line in display_text.splitlines():
        wrapped = re.findall(wrap_pattern, line)
        lines.extend(filter(lambda x: len(x) > 0, map(str.strip, wrapped)))
    return lines


class Node:
    """Represents one element in a PureData patch.

    Supports outlet indexing via node[outlet_index] syntax to create
    connections between elements.

    Attributes
    ----------
    num_inlets : int or None
        Number of inlets this node has. None means unknown/unlimited.
        Used for connection validation.
    num_outlets : int or None
        Number of outlets this node has. None means unknown/unlimited.
        Used for connection validation.
    signal_inlets : frozenset of int or None
        Inlets that accept a signal. None means unknown.
    signal_outlets : frozenset of int or None
        Outlets that emit a signal. None means unknown.
    """

    parameters: Dict[str, Any]
    hidden: bool = False
    num_inlets: Optional[int] = None
    num_outlets: Optional[int] = None
    signal_inlets: Optional[FrozenSet[int]] = None
    signal_outlets: Optional[FrozenSet[int]] = None
    # A carried statement that followed the #X connect lines in the file it was
    # read from, and so must be written back after them.
    after_connections: bool = False

    @property
    def occupies_connect_index(self) -> bool:
        """Whether PureData counts this node when numbering ``#X connect``.

        Almost everything does. ``#X declare``, ``#A`` array data and ``#X f``
        box widths are statements rather than objects, so they sit in the node
        list without taking an index; a node that returns False here shifts no
        connection.
        """
        return True

    class Outlet:
        """Reference to a specific outlet of a Node, used for creating connections."""

        owner: "Node"
        index: int

        def __init__(self, owner: "Node", index: int) -> None:
            self.owner = owner
            self.index = index

        def __repr__(self) -> str:
            return f"Outlet({self.owner!r}, {self.index})"

    def __getitem__(self, key: int) -> "Node.Outlet":
        """Get an outlet reference for creating connections.

        Parameters
        ----------
        key : int
            The outlet index (0-based)

        Returns
        -------
        Node.Outlet
            A reference to the specified outlet
        """
        if not isinstance(key, int):
            raise TypeError(f"Outlet index must be int, not {type(key).__name__}")
        if key < 0:
            raise ValueError(f"Outlet index must be non-negative, got {key}")
        if self.num_outlets is not None and key >= self.num_outlets:
            raise ValueError(
                f"Outlet index {key} out of range for {self!r} "
                f"(has {self.num_outlets} outlet{'s' if self.num_outlets != 1 else ''})"
            )
        return Node.Outlet(self, key)

    @property
    def pd_class_name(self) -> Optional[str]:
        """The PureData class name this node is validated as, or None.

        Returns the name a validator should check against a registry of known
        objects -- ``'osc~'``, ``'bng'``, ``'floatatom'``. Returns None for
        nodes that are not object boxes (messages, comments, arrays) and for
        abstractions, whose name refers to a user file rather than a built-in
        class and so cannot be looked up in any registry.
        """
        return None

    @property
    def position(self) -> Tuple[int, int]:
        if self.hidden:
            return (-1, -1)
        return (self.parameters["x_pos"], self.parameters["y_pos"])

    @property
    def dimensions(self) -> Tuple[int, int]:
        return (0, 0)

    def get_next_position(self, new_row: float, new_col: float) -> Tuple[int, int]:
        x_pos, y_pos = self.position
        dx, dy = self.dimensions
        if new_row < 1:
            x_pos += dx
            new_col -= 1
        else:
            y_pos += dy + int(ROW_HEIGHT * (new_row - 1))
        x_pos += max(0, int(COLUMN_WIDTH * new_col))
        return (x_pos, y_pos)


class Obj(Node):
    """A generic PureData object box (``#X obj``).

    Represents any object created with ``#X obj`` in PureData, such as
    ``osc~ 440``, ``+~``, ``dac~``, etc. The object's class and arguments
    are stored as a single text string.

    Parameters
    ----------
    x_pos : int
        X position in patch coordinates
    y_pos : int
        Y position in patch coordinates
    text : str
        Object text (e.g., ``'osc~ 440'``). Will be escaped for the
        PureData file format.
    num_inlets : int, optional
        Number of inlets for connection validation
    num_outlets : int, optional
        Number of outlets for connection validation
    escaped : bool, optional
        Set True when *text* is already in PureData's escaped form -- for
        example text read back out of a parsed patch. The text is then stored
        verbatim instead of being escaped a second time.
    """

    parameters: Dict[str, Any]

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        text: str,
        num_inlets: Optional[int] = None,
        num_outlets: Optional[int] = None,
        *,
        escaped: bool = False,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "text": text if escaped else escape(text),
        }
        self.num_inlets = num_inlets
        self.num_outlets = num_outlets

    def __str__(self) -> str:
        p = self.parameters
        return f"#X obj {p['x_pos']} {p['y_pos']} {p['text']};\n"

    def __repr__(self) -> str:
        p = self.parameters
        return f"Obj({p['x_pos']}, {p['y_pos']}, {p['text']!r})"

    @property
    def pd_class_name(self) -> Optional[str]:
        parts = self.parameters["text"].split()
        return parts[0] if parts else None

    @property
    def dimensions(self) -> Tuple[int, int]:
        display_lines = get_display_lines(self.parameters["text"])
        max_chars = max((len(line) for line in display_lines), default=0)
        x_size = max(MIN_ELEMENT_WIDTH, ELEMENT_PADDING + max_chars * CHAR_WIDTH)
        y_size = ELEMENT_BASE_HEIGHT + LINE_HEIGHT * len(display_lines)
        return (x_size, y_size)


class Msg(Node):
    """A message box (``#X msg``).

    Message boxes in PureData send their contents when clicked or when
    they receive a bang. They can contain literal values, comma-separated
    sequences, and ``$`` argument substitutions.

    Parameters
    ----------
    x_pos : int
        X position in patch coordinates
    y_pos : int
        Y position in patch coordinates
    text : str
        Message content. Will be escaped for the PureData file format.
    num_inlets : int, optional
        Number of inlets (default: 1). A message box has one inlet; contents
        are replaced by sending ``set ...`` to it, not through a second inlet.
    num_outlets : int, optional
        Number of outlets (default: 1)
    escaped : bool, optional
        Set True when *text* is already in PureData's escaped form (see
        :class:`Obj`).
    """

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        text: str,
        num_inlets: Optional[int] = 1,
        num_outlets: Optional[int] = 1,
        *,
        escaped: bool = False,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "text": text if escaped else escape(text),
        }
        self.num_inlets = num_inlets
        self.num_outlets = num_outlets

    def __str__(self) -> str:
        p = self.parameters
        return f"#X msg {p['x_pos']} {p['y_pos']} {p['text']};\n"

    def __repr__(self) -> str:
        p = self.parameters
        return f"Msg({p['x_pos']}, {p['y_pos']}, {p['text']!r})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        display_lines = get_display_lines(self.parameters["text"])
        max_chars = max((len(line) for line in display_lines), default=0)
        x_size = max(MIN_ELEMENT_WIDTH, ELEMENT_PADDING + max_chars * CHAR_WIDTH)
        y_size = ELEMENT_BASE_HEIGHT + LINE_HEIGHT * len(display_lines)
        return (x_size, y_size)


class Float(Node):
    """A number box (``#X floatatom``).

    Displays and edits a single floating-point value. Simpler than
    the IEM ``NumberBox`` (nbx) -- does not support logarithmic scaling
    or advanced styling.

    Parameters
    ----------
    x_pos : int
        X position in patch coordinates
    y_pos : int
        Y position in patch coordinates
    width : int
        Display width in characters (default: 5)
    lower_limit : float
        Minimum value; 0 means no limit (default: 0)
    upper_limit : float
        Maximum value; 0 means no limit (default: 0)
    label_pos : int
        Label placement: 0=left, 1=right, 2=top, 3=bottom (default: 0)
    label : str
        Label text (default: ``'-'`` for none)
    receive : str
        Receive symbol for wireless input (default: ``'-'`` for none)
    send : str
        Send symbol for wireless output (default: ``'-'`` for none)
    """

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        width: int = 5,
        lower_limit: float = 0,
        upper_limit: float = 0,
        label_pos: int = 0,
        label: str = "-",
        receive: str = "-",
        send: str = "-",
        num_inlets: Optional[int] = 1,
        num_outlets: Optional[int] = 1,
        font_size: Optional[int] = None,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "width": width,
            "lower_limit": lower_limit,
            "upper_limit": upper_limit,
            "label_pos": label_pos,
            "label": label,
            "receive": receive,
            "send": send,
            "font_size": font_size,
        }
        self.num_inlets = num_inlets
        self.num_outlets = num_outlets

    def __str__(self) -> str:
        p = self.parameters
        tail = "" if p["font_size"] is None else f" {p['font_size']}"
        return (
            f"#X floatatom {p['x_pos']} {p['y_pos']} {p['width']} "
            f"{_fmt_num(p['lower_limit'])} {_fmt_num(p['upper_limit'])} {p['label_pos']} "
            f"{p['label']} {p['receive']} {p['send']}{tail};\n"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "floatatom"

    def __repr__(self) -> str:
        p = self.parameters
        return f"Float({p['x_pos']}, {p['y_pos']}, width={p['width']})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        return (FLOATATOM_WIDTH, FLOATATOM_HEIGHT)


class Comment(Node):
    """A comment (``#X text``) -- non-functional text displayed in the patch.

    Parameters
    ----------
    x_pos, y_pos : int
        Position in patch coordinates.
    content : str
        Comment text. Escaped for the PureData file format, so a semicolon or
        comma in the text does not terminate the statement.
    escaped : bool, optional
        Set True when *content* is already in PureData's escaped form, e.g.
        text taken from a parsed patch.
    """

    def __init__(self, x_pos: int, y_pos: int, content: str = "", *, escaped: bool = False) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "content": content if escaped else escape(content),
        }
        self.num_inlets = 0
        self.num_outlets = 0

    def __str__(self) -> str:
        p = self.parameters
        return f"#X text {p['x_pos']} {p['y_pos']} {p['content']};\n"

    def __repr__(self) -> str:
        p = self.parameters
        return f"Comment({p['x_pos']}, {p['y_pos']}, {p['content']!r})"


# Comment nudging (Patcher(nudge_comments=True)). Font metrics are estimates:
# 7 px per character and 14 px per line were measured at font 12 on PureData
# 0.57, and other sizes scale from them.
COMMENT_WRAP = 60  # characters per line of a comment with no width set
COMMENT_CLEARANCE = 6  # pixels between a nudged comment and the cord it clears
IOWIDTH = 7  # inlet/outlet width at zoom 1; a cord leaves from its middle


def _font_metrics(font_size: int) -> Tuple[float, float]:
    """Estimated (character width, line height) in pixels for *font_size*."""
    return (font_size * 7 / 12, font_size * 14 / 12)


def _port_x(node: "Node", index: int, count: Optional[int]) -> float:
    """x of a cord at port *index* of *count*, spaced as PureData spaces ports.

    An unknown *count* is taken as ``index + 1``, which puts the last known
    port at the right edge.
    """
    x = node.position[0]
    n = max(count or 0, index + 1)
    if index == 0 or n < 2:
        return x + IOWIDTH // 2
    return x + (node.dimensions[0] - IOWIDTH) * index / (n - 1) + IOWIDTH // 2


def _x_in_band(
    seg: Tuple[float, float, float, float], top: float, bottom: float
) -> Optional[Tuple[float, float]]:
    """x-range of segment *seg* between *top* and *bottom*, or None if it misses."""
    x0, y0, x1, y1 = seg
    lo, hi = max(top, min(y0, y1)), min(bottom, max(y0, y1))
    if lo > hi:
        return None
    if y0 == y1:
        return (min(x0, x1), max(x0, x1))
    xs = [x0 + (x1 - x0) * (y - y0) / (y1 - y0) for y in (lo, hi)]
    return (min(xs), max(xs))


# Default subpatch canvas dimensions (pixels)
# Horizontal gap applied when spreading a subpatch's inlet/outlet objects so
# PureData orders them by creation rather than by an arbitrary tie-break.
SUBPATCH_IO_SPACING = 70
SUBPATCH_CANVAS_WIDTH = 300
SUBPATCH_CANVAS_HEIGHT = 180


class Subpatch(Node):
    """A subpatch (nested patch) within a PureData patch.

    Subpatches have a dual nature:
    1. As a Node in the parent patch with a position (x_pos, y_pos)
    2. As a container holding an inner Patch with its own coordinate system

    Coordinate System Relationship
    ------------------------------
    The subpatch's position (x_pos, y_pos) is in the PARENT patch's coordinate
    system and determines where the subpatch box appears.

    The inner patch (src) has its own INDEPENDENT coordinate system:
    - Starts at (0, 0) in the top-left corner of the subpatch canvas
    - Has its own LayoutManager for positioning elements
    - Uses canvas_width and canvas_height to define its bounds

    When the subpatch is opened in PureData, elements inside are positioned
    relative to the inner canvas, not the parent patch.

    Layout Inheritance
    ------------------
    By default, the inner patch has its own independent LayoutManager.
    Use ``inherit_layout=True`` in ``add_subpatch()`` to copy the parent's
    layout settings (margins, row/column spacing) to the inner patch.

    Examples
    --------
    >>> # Create parent and inner patches
    >>> parent = Patcher()
    >>> inner = Patcher()
    >>> inlet = inner.add('inlet')
    >>> outlet = inner.add('outlet')
    >>> inner.link(inlet, outlet)
    >>>
    >>> # Insert subpatch - position (100, 50) is in parent's coordinates
    >>> # Elements inside use inner's coordinate system
    >>> sp = parent.add_subpatch('mysubpatch', inner, x_pos=100, y_pos=50)

    Attributes
    ----------
    src : Patch
        The inner patch containing the subpatch's elements
    canvas_width : int
        Width of the subpatch canvas in pixels
    canvas_height : int
        Height of the subpatch canvas in pixels
    """

    src: "Patcher"
    canvas_width: int
    canvas_height: int

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        name: str,
        src: "Patcher",
        num_inlets: Optional[int] = None,
        num_outlets: Optional[int] = None,
        canvas_width: int = SUBPATCH_CANVAS_WIDTH,
        canvas_height: int = SUBPATCH_CANVAS_HEIGHT,
        graph_on_parent: bool = False,
        hide_name: bool = False,
        gop_width: int = 85,
        gop_height: int = 60,
        is_graph: bool = False,
        gop_rect: Tuple[float, float, float, float] = (0, 1, 1, 0),
        gop_margins: Optional[Tuple[int, int]] = (0, 0),
        canvas_x: int = 0,
        canvas_y: int = 0,
        canvas_name: str = "(subpatch)",
        canvas_font_size: int = 10,
        open_on_load: int = 0,
        restore_kind: Optional[str] = None,
    ) -> None:
        """Create a subpatch node.

        Parameters
        ----------
        x_pos : int
            X position in the PARENT patch's coordinate system
        y_pos : int
            Y position in the PARENT patch's coordinate system
        name : str
            Name displayed on the subpatch box (used as 'pd <name>')
        src : Patch
            The inner patch containing subpatch elements. Elements inside
            use their own coordinate system starting at (0, 0).
        num_inlets : int, optional
            Number of inlets (determined by 'inlet' objects inside)
        num_outlets : int, optional
            Number of outlets (determined by 'outlet' objects inside)
        canvas_width : int
            Width of the subpatch canvas (default: 300)
        canvas_height : int
            Height of the subpatch canvas (default: 180)
        graph_on_parent : bool
            If True, GUI elements inside the subpatch are visible in the
            parent patch (default: False)
        hide_name : bool
            If True, hide the subpatch name when graph_on_parent is enabled
            (default: False)
        gop_width : int
            Width of the graph-on-parent viewport in pixels (default: 85)
        gop_height : int
            Height of the graph-on-parent viewport in pixels (default: 60)
        is_graph : bool
            If True, this canvas is closed with ``#X restore <x> <y> graph;``
            rather than ``pd <name>``. That is the form PureData uses for a
            canvas holding an array (default: False)
        gop_rect : tuple of float
            The ``(x_from, y_from, x_to, y_to)`` coordinate range written on the
            ``#X coords`` line (default: ``(0, 1, 1, 0)``)
        gop_margins : tuple of int, optional
            Viewport ``(x, y)`` margins. ``None`` writes the seven-value form of
            ``#X coords``, which PureData also accepts (default: ``(0, 0)``)
        """
        self.src = src
        self.canvas_width = canvas_width
        self.canvas_height = canvas_height
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "name": name,
            "graph_on_parent": graph_on_parent,
            "hide_name": hide_name,
            "gop_width": gop_width,
            "gop_height": gop_height,
            "is_graph": is_graph,
            "gop_rect": gop_rect,
            "gop_margins": gop_margins,
            "canvas_x": canvas_x,
            "canvas_y": canvas_y,
            "canvas_name": canvas_name,
            "canvas_font_size": canvas_font_size,
            "open_on_load": open_on_load,
            "restore_kind": restore_kind,
        }
        self.num_inlets = num_inlets
        self.num_outlets = num_outlets

    def __str__(self) -> str:
        return self._render({})

    def _render(self, shifts: Dict[int, int]) -> str:
        """The subpatch statements, with comment x positions from *shifts*."""
        p = self.parameters
        coords_line = ""
        carries_own_coords = any(isinstance(n, Coords) for n in self.src.nodes)
        if p["graph_on_parent"] and not carries_own_coords:
            # PureData encodes "hide object name and arguments" in the
            # graph-on-parent flag itself: 1 = shown, 2 = hidden. There is no
            # separate field, and the two values after the flag are the
            # viewport margins.
            gop_flag = 2 if p["hide_name"] else 1
            rect = " ".join(_fmt_num(v) for v in p.get("gop_rect", (0, 1, 1, 0)))
            margins = p.get("gop_margins", (0, 0))
            tail = "" if margins is None else f" {margins[0]} {margins[1]}"
            coords_line = f"#X coords {rect} {p['gop_width']} {p['gop_height']} {gop_flag}{tail};\n"
        # A parsed subpatch keeps the kind PureData wrote ("page" and others
        # exist); one the builder created derives it from is_graph. A graph
        # canvas closes without a name.
        kind = p.get("restore_kind") or ("graph" if p.get("is_graph") else "pd")
        name = "" if kind == "graph" else p["name"]
        suffix = f" {name}" if name else ""
        restore = f"#X restore {p['x_pos']} {p['y_pos']} {kind}{suffix};\n"
        return (
            f"#N canvas {p['canvas_x']} {p['canvas_y']} "
            f"{self.canvas_width} {self.canvas_height} "
            f"{p['canvas_name']} {p['open_on_load']};\n"
            f"{self.src._subpatch_str(shifts)}"
            f"{coords_line}"
            f"{restore}"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "pd"

    def __repr__(self) -> str:
        p = self.parameters
        return f"Subpatch({p['x_pos']}, {p['y_pos']}, {p['name']!r})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        p = self.parameters
        if p["graph_on_parent"]:
            return (p["gop_width"], p["gop_height"])
        label_text = "pd " + p["name"]
        x_size = max(MIN_ELEMENT_WIDTH, ELEMENT_PADDING + len(label_text) * CHAR_WIDTH)
        return (x_size, ROW_HEIGHT)


class Abstraction(Obj):
    """Reference to an external .pd file (abstraction).

    In PureData, an abstraction is an object that loads from a .pd file.
    It appears as a regular object box, e.g. [my-synth 440 0.5].

    Parameters
    ----------
    x_pos : int
        X position in patch coordinates
    y_pos : int
        Y position in patch coordinates
    text : str
        Object text (e.g., ``'my-synth 440 0.5'``)
    num_inlets : int, optional
        Number of inlets for connection validation
    num_outlets : int, optional
        Number of outlets for connection validation
    source_path : str, optional
        Path to the .pd file on disk
    """

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        text: str,
        num_inlets: Optional[int] = None,
        num_outlets: Optional[int] = None,
        source_path: Optional[str] = None,
        *,
        escaped: bool = False,
    ) -> None:
        super().__init__(x_pos, y_pos, text, num_inlets, num_outlets, escaped=escaped)
        self._source_path = source_path

    @property
    def name(self) -> str:
        """The abstraction name (first token of text)."""
        text = self.parameters["text"]
        return text.split()[0] if text else ""

    @property
    def source_path(self) -> Optional[str]:
        """Path to the .pd file, if known."""
        return self._source_path

    @property
    def pd_class_name(self) -> Optional[str]:
        """None -- an abstraction names a user file, not a built-in class."""
        return None

    def __repr__(self) -> str:
        p = self.parameters
        return f"Abstraction({p['x_pos']}, {p['y_pos']}, {p['text']!r})"


def _infer_abstraction_io(path: str) -> Tuple[int, int]:
    """Infer inlet/outlet counts from an abstraction's .pd file.

    Parameters
    ----------
    path : str
        Path to the .pd file

    Returns
    -------
    tuple of (int, int)
        (num_inlets, num_outlets)
    """
    num_inlets, num_outlets, _, _ = _infer_abstraction_ports(path)
    return (num_inlets, num_outlets)


def _infer_abstraction_ports(path: str) -> Tuple[int, int, FrozenSet[int], FrozenSet[int]]:
    """Infer port counts and signal ports from an abstraction's .pd file.

    Only top-level ``inlet``/``outlet`` objects count; those inside subpatches
    belong to the subpatches.

    Returns
    -------
    tuple
        ``(num_inlets, num_outlets, signal_inlets, signal_outlets)``
    """
    from .ast import PdObj, parse

    with open(path, encoding="utf-8", errors="replace") as f:
        patch = parse(f.read())
    objs = [e for e in patch.elements if isinstance(e, PdObj)]
    result: List[Tuple[int, FrozenSet[int]]] = []
    for _, names in _IO_KINDS:
        io = [(e.position.x, e.class_name == names[1]) for e in objs if e.class_name in names]
        result.append((len(io), _signal_ports(io)))
    (num_inlets, signal_inlets), (num_outlets, signal_outlets) = result
    return (num_inlets, num_outlets, signal_inlets, signal_outlets)


class Array(Node):
    """A data array (``#X array``).

    Arrays store sequences of numeric data, typically used for wavetables,
    sample buffers, or lookup tables. They are hidden nodes (not displayed
    in the patch canvas) and have no inlets or outlets.

    Parameters
    ----------
    name : str
        Array name (used to reference the array from other objects)
    length : int
        Number of elements
    element_type : str
        Data type (default: ``'float'``)
    save_flag : int
        If 1, save array contents with the patch (default: 0)
    """

    def __init__(
        self, name: str, length: int, element_type: str = "float", save_flag: int = 0
    ) -> None:
        self.hidden = True
        self.parameters = {
            "name": name,
            "length": length,
            "element_type": element_type,
            "save_flag": save_flag,
        }
        self.num_inlets = 0
        self.num_outlets = 0

    def __str__(self) -> str:
        p = self.parameters
        return f"#X array {p['name']} {p['length']} {p['element_type']} {p['save_flag']};\n"

    def __repr__(self) -> str:
        p = self.parameters
        return f"Array({p['name']!r}, {p['length']})"


class Raw(Node):
    """A statement py2pd has no builder node for, carried verbatim.

    ``#X scalar``, ``#X listbox``, ``#A`` array data and ``#X f`` box widths
    have no builder representation, but a patch read with ``to_builder()`` must
    still write back what it read. The text is stored exactly as parsed.

    Parameters
    ----------
    text : str
        The statement without its trailing semicolon.
    is_object : bool
        Whether PureData counts the statement as an object on the canvas, which
        decides whether it takes a ``#X connect`` index.
    """

    def __init__(self, text: str, is_object: bool = False) -> None:
        self.hidden = True
        self.parameters = {"text": text, "is_object": is_object}
        self.num_inlets = None
        self.num_outlets = None

    @property
    def occupies_connect_index(self) -> bool:
        return bool(self.parameters["is_object"])

    def __str__(self) -> str:
        return f"{self.parameters['text']};\n"

    def __repr__(self) -> str:
        return f"Raw({self.parameters['text'][:40]!r})"


class Declare(Node):
    """A ``#X declare`` statement (search paths and libraries).

    Wraps the AST's ``PdDeclare`` rather than re-modelling it, so the builder
    writes back exactly what the parser read and ``extract_declare_paths()``
    keeps working on a patch that went through the builder.
    """

    def __init__(self, declare: "PdDeclare") -> None:
        self.hidden = True
        self.parameters = {"declare": declare}
        self.num_inlets = 0
        self.num_outlets = 0

    @property
    def occupies_connect_index(self) -> bool:
        return False

    def __str__(self) -> str:
        return f"{self.parameters['declare']}\n"

    def __repr__(self) -> str:
        return f"Declare({self.parameters['declare']!r})"


class Coords(Node):
    """An ``#X coords`` statement that no subpatch consumed.

    A subpatch folds its own ``#X coords`` into graph-on-parent parameters. One
    on the top-level canvas, or a second one inside a subpatch, has nowhere to
    go, so it is carried as its parsed ``PdCoords``.
    """

    def __init__(self, coords: "PdCoords") -> None:
        self.hidden = True
        self.parameters = {"coords": coords}
        self.num_inlets = 0
        self.num_outlets = 0

    @property
    def occupies_connect_index(self) -> bool:
        return False

    def __str__(self) -> str:
        return f"{self.parameters['coords']}\n"

    def __repr__(self) -> str:
        return f"Coords({self.parameters['coords']!r})"


# An IEM GUI colour is either a legacy packed negative integer (PureData < 0.47)
# or a hex string such as ``#fcfcfc`` (PureData >= 0.47). Both are accepted and
# written out unchanged.
IemColor = Union[int, str]

# IEM GUI default colors (PureData standard)
IEM_BG_COLOR = -262144  # Gray background
IEM_FG_COLOR = -1  # White foreground
IEM_LABEL_COLOR = -1  # White label
IEM_DEFAULT_SIZE = 15  # Default size for bang/toggle


class Bang(Node):
    """A bang button (bng) - sends a bang message when clicked.

    Bang buttons are the most basic trigger in PureData. They flash briefly
    when activated and send a 'bang' message to connected objects.

    Attributes
    ----------
    size : int
        Width and height in pixels (default: 15)
    hold : int
        Flash hold time in milliseconds (default: 250)
    interrupt : int
        Flash interrupt time in milliseconds (default: 50)
    init : int
        If 1, send bang on load (default: 0)
    send : str
        Send symbol for wireless connection (default: 'empty')
    receive : str
        Receive symbol for wireless connection (default: 'empty')
    label : str
        Label text (default: 'empty')
    """

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        size: int = IEM_DEFAULT_SIZE,
        hold: int = 250,
        interrupt: int = 50,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 17,
        label_y: int = 7,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "size": size,
            "hold": hold,
            "interrupt": interrupt,
            "init": init,
            "send": send,
            "receive": receive,
            "label": label,
            "label_x": label_x,
            "label_y": label_y,
            "font": font,
            "font_size": font_size,
            "bg_color": bg_color,
            "fg_color": fg_color,
            "label_color": label_color,
        }
        self.num_inlets = 1
        self.num_outlets = 1

    def __str__(self) -> str:
        p = self.parameters
        return (
            f"#X obj {p['x_pos']} {p['y_pos']} bng {p['size']} {p['hold']} "
            f"{p['interrupt']} {p['init']} {p['send']} {p['receive']} "
            f"{p['label']} {p['label_x']} {p['label_y']} {p['font']} "
            f"{p['font_size']} {p['bg_color']} {p['fg_color']} {p['label_color']};\n"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "bng"

    def __repr__(self) -> str:
        p = self.parameters
        return f"Bang({p['x_pos']}, {p['y_pos']}, size={p['size']})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        s = self.parameters["size"]
        return (s, s)


class Toggle(Node):
    """A toggle button (tgl) - stores and outputs 0 or non-zero value.

    Toggle buttons maintain an on/off state. When clicked, they alternate
    between 0 and their default value (typically 1).

    Attributes
    ----------
    size : int
        Width and height in pixels (default: 15)
    init : int
        If 1, output init_value on load (default: 0)
    init_value : int
        Value to output on load if init=1 (default: 0)
    default_value : int
        Value when toggled on (default: 1)
    """

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        size: int = IEM_DEFAULT_SIZE,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 17,
        label_y: int = 7,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: int = 0,
        default_value: int = 1,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "size": size,
            "init": init,
            "send": send,
            "receive": receive,
            "label": label,
            "label_x": label_x,
            "label_y": label_y,
            "font": font,
            "font_size": font_size,
            "bg_color": bg_color,
            "fg_color": fg_color,
            "label_color": label_color,
            "init_value": init_value,
            "default_value": default_value,
        }
        self.num_inlets = 1
        self.num_outlets = 1

    def __str__(self) -> str:
        p = self.parameters
        return (
            f"#X obj {p['x_pos']} {p['y_pos']} tgl {p['size']} {p['init']} "
            f"{p['send']} {p['receive']} {p['label']} "
            f"{p['label_x']} {p['label_y']} {p['font']} {p['font_size']} "
            f"{p['bg_color']} {p['fg_color']} {p['label_color']} "
            f"{p['init_value']} {p['default_value']};\n"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "tgl"

    def __repr__(self) -> str:
        p = self.parameters
        return f"Toggle({p['x_pos']}, {p['y_pos']}, size={p['size']})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        s = self.parameters["size"]
        return (s, s)


class Symbol(Node):
    """A symbol input box (symbolatom) - displays and edits symbol values.

    Similar to floatatom but for symbol (string) data instead of numbers.
    """

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        width: int = 10,
        lower_limit: float = 0,
        upper_limit: float = 0,
        label_pos: int = 0,
        label: str = "-",
        receive: str = "-",
        send: str = "-",
        font_size: Optional[int] = None,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "width": width,
            "lower_limit": lower_limit,
            "upper_limit": upper_limit,
            "label_pos": label_pos,
            "label": label,
            "receive": receive,
            "send": send,
            "font_size": font_size,
        }
        self.num_inlets = 1
        self.num_outlets = 1

    def __str__(self) -> str:
        p = self.parameters
        tail = "" if p["font_size"] is None else f" {p['font_size']}"
        return (
            f"#X symbolatom {p['x_pos']} {p['y_pos']} {p['width']} "
            f"{_fmt_num(p['lower_limit'])} {_fmt_num(p['upper_limit'])} {p['label_pos']} "
            f"{p['label']} {p['receive']} {p['send']}{tail};\n"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "symbolatom"

    def __repr__(self) -> str:
        p = self.parameters
        return f"Symbol({p['x_pos']}, {p['y_pos']}, width={p['width']})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        return (self.parameters["width"] * CHAR_WIDTH, ROW_HEIGHT)


class NumberBox(Node):
    """IEM GUI number box (nbx) - numeric input with more features than floatatom.

    Unlike floatatom, nbx supports:
    - Logarithmic scaling
    - Different display modes
    - More control over appearance
    """

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        width: int = 5,
        height: int = 14,
        min_val: float = -1e37,
        max_val: float = 1e37,
        log_flag: int = 0,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 0,
        label_y: int = -8,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: float = 0,
        log_height: int = 256,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "width": width,
            "height": height,
            "min_val": min_val,
            "max_val": max_val,
            "log_flag": log_flag,
            "init": init,
            "send": send,
            "receive": receive,
            "label": label,
            "label_x": label_x,
            "label_y": label_y,
            "font": font,
            "font_size": font_size,
            "bg_color": bg_color,
            "fg_color": fg_color,
            "label_color": label_color,
            "init_value": init_value,
            "log_height": log_height,
        }
        self.num_inlets = 1
        self.num_outlets = 1

    def __str__(self) -> str:
        p = self.parameters
        return (
            f"#X obj {p['x_pos']} {p['y_pos']} nbx {p['width']} {p['height']} "
            f"{_fmt_num(p['min_val'])} {_fmt_num(p['max_val'])} {p['log_flag']} {p['init']} "
            f"{p['send']} {p['receive']} {p['label']} "
            f"{p['label_x']} {p['label_y']} {p['font']} {p['font_size']} "
            f"{p['bg_color']} {p['fg_color']} {p['label_color']} "
            f"{_fmt_num(p['init_value'])} {p['log_height']};\n"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "nbx"

    def __repr__(self) -> str:
        p = self.parameters
        return f"NumberBox({p['x_pos']}, {p['y_pos']}, width={p['width']})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        return (self.parameters["width"] * CHAR_WIDTH, self.parameters["height"])


class VSlider(Node):
    """Vertical slider (vsl) - outputs values based on slider position.

    The slider outputs values between min and max as the user drags it.
    """

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        width: int = 15,
        height: int = 128,
        min_val: float = 0,
        max_val: float = 127,
        log_flag: int = 0,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 0,
        label_y: int = -9,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: float = 0,
        steady: int = 1,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "width": width,
            "height": height,
            "min_val": min_val,
            "max_val": max_val,
            "log_flag": log_flag,
            "init": init,
            "send": send,
            "receive": receive,
            "label": label,
            "label_x": label_x,
            "label_y": label_y,
            "font": font,
            "font_size": font_size,
            "bg_color": bg_color,
            "fg_color": fg_color,
            "label_color": label_color,
            "init_value": init_value,
            "steady": steady,
        }
        self.num_inlets = 1
        self.num_outlets = 1

    def __str__(self) -> str:
        p = self.parameters
        return (
            f"#X obj {p['x_pos']} {p['y_pos']} vsl {p['width']} {p['height']} "
            f"{_fmt_num(p['min_val'])} {_fmt_num(p['max_val'])} {p['log_flag']} {p['init']} "
            f"{p['send']} {p['receive']} {p['label']} "
            f"{p['label_x']} {p['label_y']} {p['font']} {p['font_size']} "
            f"{p['bg_color']} {p['fg_color']} {p['label_color']} "
            f"{_fmt_num(p['init_value'])} {p['steady']};\n"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "vsl"

    def __repr__(self) -> str:
        p = self.parameters
        return f"VSlider({p['x_pos']}, {p['y_pos']}, {p['width']}x{p['height']})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        return (self.parameters["width"], self.parameters["height"])


class HSlider(Node):
    """Horizontal slider (hsl) - outputs values based on slider position."""

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        width: int = 128,
        height: int = 15,
        min_val: float = 0,
        max_val: float = 127,
        log_flag: int = 0,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = -2,
        label_y: int = -8,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: float = 0,
        steady: int = 1,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "width": width,
            "height": height,
            "min_val": min_val,
            "max_val": max_val,
            "log_flag": log_flag,
            "init": init,
            "send": send,
            "receive": receive,
            "label": label,
            "label_x": label_x,
            "label_y": label_y,
            "font": font,
            "font_size": font_size,
            "bg_color": bg_color,
            "fg_color": fg_color,
            "label_color": label_color,
            "init_value": init_value,
            "steady": steady,
        }
        self.num_inlets = 1
        self.num_outlets = 1

    def __str__(self) -> str:
        p = self.parameters
        return (
            f"#X obj {p['x_pos']} {p['y_pos']} hsl {p['width']} {p['height']} "
            f"{_fmt_num(p['min_val'])} {_fmt_num(p['max_val'])} {p['log_flag']} {p['init']} "
            f"{p['send']} {p['receive']} {p['label']} "
            f"{p['label_x']} {p['label_y']} {p['font']} {p['font_size']} "
            f"{p['bg_color']} {p['fg_color']} {p['label_color']} "
            f"{_fmt_num(p['init_value'])} {p['steady']};\n"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "hsl"

    def __repr__(self) -> str:
        p = self.parameters
        return f"HSlider({p['x_pos']}, {p['y_pos']}, {p['width']}x{p['height']})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        return (self.parameters["width"], self.parameters["height"])


class VRadio(Node):
    """Vertical radio buttons (vradio) - selects one of N options.

    Outputs the index (0 to number-1) of the selected button.
    """

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        size: int = 15,
        new_old: int = 0,
        init: int = 0,
        number: int = 8,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 0,
        label_y: int = -8,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: int = 0,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "size": size,
            "new_old": new_old,
            "init": init,
            "number": number,
            "send": send,
            "receive": receive,
            "label": label,
            "label_x": label_x,
            "label_y": label_y,
            "font": font,
            "font_size": font_size,
            "bg_color": bg_color,
            "fg_color": fg_color,
            "label_color": label_color,
            "init_value": init_value,
        }
        self.num_inlets = 1
        self.num_outlets = 1

    def __str__(self) -> str:
        p = self.parameters
        return (
            f"#X obj {p['x_pos']} {p['y_pos']} vradio {p['size']} {p['new_old']} "
            f"{p['init']} {p['number']} {p['send']} {p['receive']} {p['label']} "
            f"{p['label_x']} {p['label_y']} {p['font']} {p['font_size']} "
            f"{p['bg_color']} {p['fg_color']} {p['label_color']} {p['init_value']};\n"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "vradio"

    def __repr__(self) -> str:
        p = self.parameters
        return f"VRadio({p['x_pos']}, {p['y_pos']}, number={p['number']})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        s = self.parameters["size"]
        n = self.parameters["number"]
        return (s, s * n)


class HRadio(Node):
    """Horizontal radio buttons (hradio) - selects one of N options."""

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        size: int = 15,
        new_old: int = 0,
        init: int = 0,
        number: int = 8,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 0,
        label_y: int = -8,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: int = 0,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "size": size,
            "new_old": new_old,
            "init": init,
            "number": number,
            "send": send,
            "receive": receive,
            "label": label,
            "label_x": label_x,
            "label_y": label_y,
            "font": font,
            "font_size": font_size,
            "bg_color": bg_color,
            "fg_color": fg_color,
            "label_color": label_color,
            "init_value": init_value,
        }
        self.num_inlets = 1
        self.num_outlets = 1

    def __str__(self) -> str:
        p = self.parameters
        return (
            f"#X obj {p['x_pos']} {p['y_pos']} hradio {p['size']} {p['new_old']} "
            f"{p['init']} {p['number']} {p['send']} {p['receive']} {p['label']} "
            f"{p['label_x']} {p['label_y']} {p['font']} {p['font_size']} "
            f"{p['bg_color']} {p['fg_color']} {p['label_color']} {p['init_value']};\n"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "hradio"

    def __repr__(self) -> str:
        p = self.parameters
        return f"HRadio({p['x_pos']}, {p['y_pos']}, number={p['number']})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        s = self.parameters["size"]
        n = self.parameters["number"]
        return (s * n, s)


class Canvas(Node):
    """Canvas/background (cnv) - decorative rectangle for grouping objects.

    Canvas objects are purely visual - they have no audio function.
    Useful for organizing patches visually with colored backgrounds.
    """

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        size: int = 15,
        width: int = 100,
        height: int = 60,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 20,
        label_y: int = 12,
        font: int = 0,
        font_size: int = 14,
        bg_color: IemColor = -233017,
        label_color: IemColor = IEM_LABEL_COLOR,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "size": size,
            "width": width,
            "height": height,
            "send": send,
            "receive": receive,
            "label": label,
            "label_x": label_x,
            "label_y": label_y,
            "font": font,
            "font_size": font_size,
            "bg_color": bg_color,
            "label_color": label_color,
        }
        self.num_inlets = 1
        self.num_outlets = 1

    def __str__(self) -> str:
        p = self.parameters
        return (
            f"#X obj {p['x_pos']} {p['y_pos']} cnv {p['size']} {p['width']} "
            f"{p['height']} {p['send']} {p['receive']} {p['label']} "
            f"{p['label_x']} {p['label_y']} {p['font']} {p['font_size']} "
            f"{p['bg_color']} {p['label_color']} 0;\n"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "cnv"

    def __repr__(self) -> str:
        p = self.parameters
        return f"Canvas({p['x_pos']}, {p['y_pos']}, {p['width']}x{p['height']})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        return (self.parameters["width"], self.parameters["height"])


class VU(Node):
    """VU meter (vu) - displays audio level.

    Receives RMS level on inlet 0 and peak level on inlet 1.
    No outlets - purely for display.
    """

    def __init__(
        self,
        x_pos: int,
        y_pos: int,
        width: int = 15,
        height: int = 120,
        receive: str = "empty",
        label: str = "empty",
        label_x: int = -1,
        label_y: int = -8,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        scale: int = 1,
    ) -> None:
        self.parameters = {
            "x_pos": x_pos,
            "y_pos": y_pos,
            "width": width,
            "height": height,
            "receive": receive,
            "label": label,
            "label_x": label_x,
            "label_y": label_y,
            "font": font,
            "font_size": font_size,
            "bg_color": bg_color,
            "label_color": label_color,
            "scale": scale,
        }
        self.num_inlets = 2  # RMS and peak
        self.num_outlets = 0

    def __str__(self) -> str:
        p = self.parameters
        return (
            f"#X obj {p['x_pos']} {p['y_pos']} vu {p['width']} {p['height']} "
            f"{p['receive']} {p['label']} "
            f"{p['label_x']} {p['label_y']} {p['font']} {p['font_size']} "
            f"{p['bg_color']} {p['label_color']} {p['scale']} 0;\n"
        )

    @property
    def pd_class_name(self) -> Optional[str]:
        return "vu"

    def __repr__(self) -> str:
        p = self.parameters
        return f"VU({p['x_pos']}, {p['y_pos']}, {p['width']}x{p['height']})"

    @property
    def dimensions(self) -> Tuple[int, int]:
        return (self.parameters["width"], self.parameters["height"])


# Message boxes, atoms and IEM GUIs neither accept nor emit a signal.
_CONTROL_ONLY: Tuple[type[Node], ...] = (
    Msg, Float, Comment, Array, Bang, Toggle, Symbol, NumberBox,
    VSlider, HSlider, VRadio, HRadio, Canvas, VU,
)  # fmt: skip
for _cls in _CONTROL_ONLY:
    _cls.signal_inlets = _cls.signal_outlets = frozenset()


# Pd object registry: maps class names to (num_inlets, num_outlets).
# None means unknown -- connection validation is skipped for that end.
#
# The counts below were measured against Pd 0.55 by generating probe patches
# and reading back which "connection failed" errors Pd reported, rather than
# transcribed from memory.  Classes whose arity depends on creation arguments
# (dac~, trigger, pack, route, ...) are not expressible as a fixed pair; those
# live in PD_OBJECT_IO_RULES below and are resolved by lookup_object_io().
PD_OBJECT_REGISTRY: Dict[str, Tuple[Optional[int], Optional[int]]] = {
    # Audio oscillators/sources
    "osc~": (2, 1),
    "phasor~": (2, 1),
    "noise~": (1, 1),
    "tabosc4~": (2, 1),
    # Audio math
    "+~": (2, 1),
    "-~": (2, 1),
    "*~": (2, 1),
    "/~": (2, 1),
    "clip~": (3, 1),
    "wrap~": (1, 1),
    "abs~": (1, 1),
    "sqrt~": (1, 1),
    # Audio filters
    "lop~": (2, 1),
    "hip~": (2, 1),
    "bp~": (3, 1),
    "vcf~": (3, 2),
    # Audio I/O
    "line~": (2, 1),
    "vline~": (3, 1),
    "env~": (1, 1),
    "threshold~": (2, 2),
    # Audio delay
    "delwrite~": (1, 0),
    "delread~": (1, 1),
    "delread4~": (1, 1),
    "vd~": (1, 1),
    # Audio tables
    "tabread~": (1, 1),
    "tabread4~": (2, 1),
    "tabwrite~": (1, 0),
    "tabsend~": (1, 0),
    "tabreceive~": (1, 1),
    # Control math
    "+": (2, 1),
    "-": (2, 1),
    "*": (2, 1),
    "/": (2, 1),
    "mod": (2, 1),
    "div": (2, 1),
    "pow": (2, 1),
    "abs": (1, 1),
    "sqrt": (1, 1),
    "min": (2, 1),
    "max": (2, 1),
    "random": (2, 1),
    # Control comparison
    "==": (2, 1),
    "!=": (2, 1),
    ">": (2, 1),
    "<": (2, 1),
    ">=": (2, 1),
    "<=": (2, 1),
    "&&": (2, 1),
    "||": (2, 1),
    # Control routing
    "spigot": (2, 1),
    "swap": (2, 2),
    "moses": (2, 2),
    # Control time
    "delay": (2, 1),
    "metro": (2, 1),
    "timer": (2, 1),
    "pipe": (None, None),
    "line": (3, 1),
    # Control data
    "float": (2, 1),
    "f": (2, 1),
    "int": (2, 1),
    "i": (2, 1),
    "symbol": (2, 1),
    "value": (1, 1),
    "v": (1, 1),
    # Control I/O
    "send": (1, 0),
    "s": (1, 0),
    "receive": (0, 1),
    "r": (0, 1),
    "throw~": (1, 0),
    "catch~": (1, 1),
    "send~": (1, 0),
    "s~": (1, 0),
    "receive~": (1, 1),
    "r~": (1, 1),
    # Misc control
    "bang": (1, 1),
    "loadbang": (0, 1),
    "print": (1, 0),
    "inlet": (0, 1),
    "outlet": (1, 0),
    "inlet~": (0, 2),
    "outlet~": (1, 0),
    "change": (1, 1),
    "stripnote": (2, 2),
    "makenote": (3, 2),
    "tabread": (1, 1),
    "tabwrite": (2, 0),
    # MIDI
    "notein": (0, 3),
    "noteout": (3, 0),
    "ctlin": (0, 3),
    "ctlout": (3, 0),
    "bendin": (0, 2),
    "bendout": (2, 0),
    "midiin": (0, 2),
    "midiout": (2, 0),
}


IoRule = Callable[[Tuple[str, ...]], Tuple[Optional[int], Optional[int]]]


def _io_dac(args: Tuple[str, ...]) -> Tuple[Optional[int], Optional[int]]:
    """[dac~] takes one inlet per named channel, or two when unnamed."""
    return (len(args) or 2, 0)


def _io_adc(args: Tuple[str, ...]) -> Tuple[Optional[int], Optional[int]]:
    """[adc~] takes one outlet per named channel, or two when unnamed."""
    return (1, len(args) or 2)


def _io_trigger(args: Tuple[str, ...]) -> Tuple[Optional[int], Optional[int]]:
    """[trigger]/[t] has one outlet per type argument (two when bare)."""
    return (1, len(args) or 2)


def _io_pack(args: Tuple[str, ...]) -> Tuple[Optional[int], Optional[int]]:
    """[pack] has one inlet per element (two when bare)."""
    return (len(args) or 2, 1)


def _io_unpack(args: Tuple[str, ...]) -> Tuple[Optional[int], Optional[int]]:
    """[unpack] has one outlet per element (two when bare)."""
    return (1, len(args) or 2)


def _io_select(args: Tuple[str, ...]) -> Tuple[Optional[int], Optional[int]]:
    """[select]/[route] -- a single test value keeps the right inlet."""
    if len(args) <= 1:
        return (2, 2)
    return (1, len(args) + 1)


_LIST_METHOD_IO: Dict[str, Tuple[Optional[int], Optional[int]]] = {
    "append": (2, 1),
    "prepend": (2, 1),
    "split": (2, 3),
    "trim": (1, 1),
    "length": (1, 1),
    "store": (2, 2),
    "fromsymbol": (1, 1),
    "tosymbol": (1, 1),
}


def _io_list(args: Tuple[str, ...]) -> Tuple[Optional[int], Optional[int]]:
    """[list <method>] -- arity depends on the method selector."""
    method = args[0] if args else "append"
    return _LIST_METHOD_IO.get(method, (None, None))


# Classes whose inlet/outlet counts depend on their creation arguments.
PD_OBJECT_IO_RULES: Dict[str, IoRule] = {
    "dac~": _io_dac,
    "adc~": _io_adc,
    "trigger": _io_trigger,
    "t": _io_trigger,
    "pack": _io_pack,
    "unpack": _io_unpack,
    "select": _io_select,
    "sel": _io_select,
    "route": _io_select,
    "list": _io_list,
}


ObjectRegistry = Mapping[str, Tuple[Optional[int], Optional[int]]]


def lookup_object_io(
    text: str, registry: Optional[ObjectRegistry] = None
) -> Tuple[Optional[int], Optional[int]]:
    """Resolve the inlet/outlet counts for an object from its full text.

    Parameters
    ----------
    text : str
        Object text including creation arguments, e.g. ``'dac~ 1 2 3 4'``.
    registry : mapping, optional
        Extra ``name -> (num_inlets, num_outlets)`` entries, such as the result
        of ``discover_externals()``. Consulted after the built-in classes,
        which PureData also resolves first.

    Returns
    -------
    tuple of (int or None, int or None)
        ``(num_inlets, num_outlets)``. ``None`` for either element means the
        count is unknown and connection validation should be skipped for that
        end -- which is the case for every object found in neither registry.
    """
    parts = text.split()
    if not parts:
        return (None, None)
    class_name = parts[0]
    rule = PD_OBJECT_IO_RULES.get(class_name)
    if rule is not None:
        return rule(tuple(parts[1:]))
    if class_name in PD_OBJECT_REGISTRY:
        return PD_OBJECT_REGISTRY[class_name]
    if registry is not None:
        return registry.get(class_name, (None, None))
    return (None, None)


# Ports that carry a signal, as (signal inlets, signal outlets). Measured
# against Pd 0.57 by connecting [sig~] to each inlet and each outlet to
# [print] with DSP on, and reading back "audio signal outlet connected to
# nonsignal inlet". Every other class in PD_OBJECT_REGISTRY and
# PD_OBJECT_IO_RULES has control ports only.
_SIGNAL_PORTS: Dict[str, Tuple[FrozenSet[int], FrozenSet[int]]] = {
    name: (frozenset(ins), frozenset(outs))
    for name, ins, outs in [
        ("osc~", [0], [0]),
        ("phasor~", [0], [0]),
        ("noise~", [], [0]),
        ("tabosc4~", [0], [0]),
        ("+~", [0, 1], [0]),
        ("-~", [0, 1], [0]),
        ("*~", [0, 1], [0]),
        ("/~", [0, 1], [0]),
        ("clip~", [0], [0]),
        ("wrap~", [0], [0]),
        ("abs~", [0], [0]),
        ("sqrt~", [0], [0]),
        ("lop~", [0, 1], [0]),
        ("hip~", [0], [0]),
        ("bp~", [0], [0]),
        ("vcf~", [0, 1], [0, 1]),
        ("line~", [], [0]),
        ("vline~", [], [0]),
        ("env~", [0], []),
        ("threshold~", [0], []),
        ("delwrite~", [0], []),
        ("delread~", [], [0]),
        ("delread4~", [0], [0]),
        ("vd~", [0], [0]),
        ("tabread~", [0], [0]),
        ("tabread4~", [0, 1], [0]),
        ("tabwrite~", [0], []),
        ("tabsend~", [0], []),
        ("tabreceive~", [], [0]),
        ("throw~", [0], []),
        ("catch~", [], [0]),
        ("send~", [0], []),
        ("s~", [0], []),
        ("receive~", [], [0]),
        ("r~", [], [0]),
        ("inlet~", [], [0]),
        ("outlet~", [0], []),
    ]
}

# Given a creation argument, these take a float in the right inlet, not a signal.
_SIGNAL_BINOPS = frozenset({"+~", "-~", "*~", "/~"})


def lookup_signal_ports(
    text: str,
) -> Tuple[Optional[FrozenSet[int]], Optional[FrozenSet[int]]]:
    """Resolve which inlets accept a signal and which outlets emit one.

    Parameters
    ----------
    text : str
        Object text including creation arguments, e.g. ``'*~ 0.5'``.

    Returns
    -------
    tuple of (frozenset or None, frozenset or None)
        ``(signal_inlets, signal_outlets)``, or ``(None, None)`` for an object
        outside the built-in registry.
    """
    parts = text.split()
    if not parts:
        return (None, None)
    class_name, args = parts[0], parts[1:]
    if class_name == "dac~":
        return (frozenset(range(len(args) or 2)), frozenset())
    if class_name == "adc~":
        return (frozenset(), frozenset(range(len(args) or 2)))
    ports = _SIGNAL_PORTS.get(class_name)
    if ports is not None:
        if class_name in _SIGNAL_BINOPS and args:
            return (frozenset({0}), ports[1])
        return ports
    if class_name in PD_OBJECT_REGISTRY or class_name in PD_OBJECT_IO_RULES:
        return (frozenset(), frozenset())
    return (None, None)


# Types that are never removed by optimize() -- they either have side effects
# (send/receive, loadbang), carry user-visible information (Comment, Msg, GUI),
# encapsulate sub-graphs that may use wireless connections internally, or are
# statements py2pd carries without modelling (Raw, Declare, Coords).
_PROTECTED_TYPES = (
    Raw,
    Declare,
    Coords,
    Comment,
    Subpatch,
    Abstraction,
    Array,
    Msg,
    Bang,
    Toggle,
    Symbol,
    NumberBox,
    VSlider,
    HSlider,
    VRadio,
    HRadio,
    Canvas,
    VU,
    Float,
)

# Default/inactive values for send/receive parameters across Pd object types.
_SEND_RECEIVE_INACTIVE = frozenset({"empty", "-", ""})

# Object classes that do their job without any patch cords attached, so
# "disconnected" says nothing about whether they are used. Removing one of
# these changes what the patch does:
#
#   inlet/outlet   define the enclosing subpatch's own inlets and outlets
#   table/array    declare storage other objects address by name
#   text/struct    declare data structures addressed by name
#   block~/switch~ configure the canvas's block size and DSP switching
#   declare/import set the patch's search path and libraries
#   namecanvas     names the canvas for messages sent to it
#   pd~            runs a subprocess
_STRUCTURAL_OBJECTS = frozenset(
    {
        "inlet",
        "inlet~",
        "outlet",
        "outlet~",
        "table",
        "array",
        "text",
        "struct",
        "block~",
        "switch~",
        "declare",
        "import",
        "namecanvas",
        "pd~",
    }
)


def _resolve_bypasses(
    bypass: Dict[Node, Tuple["Connection", "Connection"]],
) -> List["Connection"]:
    """Turn per-node bypass pairs into direct predecessor-to-successor connections.

    *bypass* maps each node being collapsed to its single incoming
    and single outgoing connection. A chain of adjacent collapsed nodes
    (``a -> p1 -> p2 -> b``) must yield one connection ``a -> b``, so each end is
    walked through any further collapsed nodes until it reaches a surviving one.

    Parameters
    ----------
    bypass : dict
        Node -> (incoming connection, outgoing connection).

    Returns
    -------
    list of Connection
        One connection per collapsed chain. Chains that form a closed cycle of
        collapsed nodes yield nothing, since no surviving endpoint exists.
    """
    results: List[Connection] = []
    for node, (inc, out) in bypass.items():
        # Only start from the head of a chain: if this node's predecessor is
        # itself being collapsed, the head will emit the connection instead.
        if inc.source in bypass:
            continue

        # Walk forward through collapsed nodes to the first survivor.
        sink, inlet_index = out.sink, out.inlet_index
        seen: Set[Node] = {node}
        while sink in bypass and sink not in seen:
            seen.add(sink)
            next_out = bypass[sink][1]
            sink, inlet_index = next_out.sink, next_out.inlet_index
        if sink in bypass:
            continue  # cycle of collapsed nodes -- nothing survives to connect

        results.append(Connection(inc.source, inc.outlet_index, sink, inlet_index))
    return results


def _signal_mismatch(source: Node, outlet: int, sink: Node, inlet: int) -> Optional[str]:
    """Describe a signal outlet wired to a control-only inlet, or return None.

    PureData loads such a patch silently, then drops the connection when DSP
    starts ("audio signal outlet connected to nonsignal inlet (ignored)").
    """
    if source.signal_outlets is None or sink.signal_inlets is None:
        return None
    if sink.num_inlets is not None and inlet >= sink.num_inlets:
        return None  # out of range, reported as such
    if outlet in source.signal_outlets and inlet not in sink.signal_inlets:
        return (
            f"Outlet {outlet} of {source!r} is a signal, but inlet {inlet} of {sink!r} "
            f"is control only; PureData ignores this connection"
        )
    return None


def _has_active_send_receive(node: Node) -> bool:
    """Return True if *node* has a send or receive parameter set to a non-default value."""
    params = node.parameters
    for key in ("send", "receive"):
        val = params.get(key)
        if val is not None and val not in _SEND_RECEIVE_INACTIVE:
            return True
    return False


@dataclass(frozen=True, slots=True)
class Connection:
    """A connection (patch cord) between two nodes.

    Endpoints are node references. Their ``#X connect`` indices are computed
    when the patch is written, so removing or replacing a node cannot leave a
    cord pointing at the wrong object.

    Parameters
    ----------
    source : Node
        The node the cord leaves from
    outlet_index : int
        Outlet index on the source node (0-based)
    sink : Node
        The node the cord arrives at
    inlet_index : int
        Inlet index on the sink node (0-based)
    """

    source: Node
    outlet_index: int
    sink: Node
    inlet_index: int

    def __repr__(self) -> str:
        return (
            f"Connection({self.source!r}, {self.outlet_index}, {self.sink!r}, {self.inlet_index})"
        )


OutletList = Union[Node.Outlet, Sequence[Node.Outlet]]


class LayoutManager:
    """Manages automatic positioning of elements in a patch.

    The layout manager tracks the current row state and computes positions
    for new elements based on relative positioning parameters (new_row, new_col)
    or allows absolute positioning to override.

    This class can be subclassed to implement different layout algorithms.

    Attributes
    ----------
    row_head : Node or None
        The first node of the current row (used as anchor for new rows)
    row_tail : Node or None
        The last node of the current row (used as anchor for same-row placement)
    default_margin : int
        Default margin from canvas edge for first element
    row_height : int
        Base height added between rows
    column_width : int
        Base width used for column offset calculations
    """

    row_head: Optional[Node]
    row_tail: Optional[Node]

    def __init__(
        self,
        default_margin: int = DEFAULT_MARGIN,
        row_height: int = ROW_HEIGHT,
        column_width: int = COLUMN_WIDTH,
    ) -> None:
        """Initialize the layout manager.

        Parameters
        ----------
        default_margin : int
            Margin from canvas edge for first element (default: 25)
        row_height : int
            Base height between rows (default: 25)
        column_width : int
            Base width for column offsets (default: 50)
        """
        self.row_head = None
        self.row_tail = None
        self.default_margin = default_margin
        self.row_height = row_height
        self.column_width = column_width

    def reset(self) -> None:
        """Reset layout state, clearing row anchors."""
        self.row_head = None
        self.row_tail = None

    def compute_position(
        self, new_row: float, new_col: float, x_pos: int = -1, y_pos: int = -1
    ) -> Tuple[int, int]:
        """Compute the position for a new element.

        Parameters
        ----------
        new_row : float
            0 to continue current row, 1 to start new row.
            Values > 1 add additional top margin.
        new_col : float
            0 to keep current baseline, values > 0 add left margin.
        x_pos : int
            Absolute x position (-1 to use relative positioning)
        y_pos : int
            Absolute y position (-1 to use relative positioning)

        Returns
        -------
        tuple of (int, int)
            The computed (x, y) position
        """
        # Absolute positioning overrides relative
        if x_pos >= 0 and y_pos >= 0:
            return (x_pos, y_pos)

        # Determine anchor node based on whether starting new row
        if new_row < 1:
            anchor = self.row_tail
        else:
            anchor = self.row_head

        # First element or no anchor - use default margin
        if anchor is None:
            return (self.default_margin, self.default_margin)

        # Calculate position relative to anchor
        return self._compute_relative_position(anchor, new_row, new_col)

    def _compute_relative_position(
        self, anchor: Node, new_row: float, new_col: float
    ) -> Tuple[int, int]:
        """Compute position relative to an anchor node.

        This method can be overridden in subclasses to implement
        different layout algorithms.

        Parameters
        ----------
        anchor : Node
            The node to position relative to
        new_row : float
            Row offset parameter
        new_col : float
            Column offset parameter

        Returns
        -------
        tuple of (int, int)
            The computed (x, y) position
        """
        x_pos, y_pos = anchor.position
        dx, dy = anchor.dimensions

        if new_row < 1:
            # Continue on same row - position to the right
            x_pos += dx
            new_col -= 1
        else:
            # New row - position below with optional extra margin
            y_pos += dy + int(self.row_height * (new_row - 1))

        # Apply column offset
        x_pos += max(0, int(self.column_width * new_col))

        return (x_pos, y_pos)

    def register_node(self, node: Node, new_row: float, new_col: float, was_absolute: bool) -> None:
        """Register a node after placement, updating layout state.

        Parameters
        ----------
        node : Node
            The node that was just placed
        new_row : float
            The new_row parameter used for placement
        new_col : float
            The new_col parameter used for placement
        was_absolute : bool
            Whether absolute positioning was used
        """
        self.row_tail = node

        # Update row_head if:
        # - Using absolute positioning
        # - First node (row_head is None)
        # - Starting a new column (new_col > 0)
        # - Starting a new row (new_row >= 1)
        if was_absolute or self.row_head is None or new_col > 0 or new_row >= 1:
            self.row_head = node

    def place_node(
        self,
        node: Node,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
    ) -> Tuple[int, int]:
        """Compute position for a node and register it.

        This is a convenience method that combines compute_position
        and register_node. Note: this does NOT update the node's position,
        it only computes where it should go and updates layout state.

        Parameters
        ----------
        node : Node
            The node to place (used for registering after placement)
        new_row : float
            Row positioning parameter
        new_col : float
            Column positioning parameter
        x_pos : int
            Absolute x position (-1 for relative)
        y_pos : int
            Absolute y position (-1 for relative)

        Returns
        -------
        tuple of (int, int)
            The computed position
        """
        was_absolute = x_pos >= 0 and y_pos >= 0
        position = self.compute_position(new_row, new_col, x_pos, y_pos)
        self.register_node(node, new_row, new_col, was_absolute)
        return position


class GridLayoutManager(LayoutManager):
    """A layout manager that places nodes in a grid pattern.

    Nodes are placed left-to-right, wrapping to a new row after
    reaching the specified number of columns.

    Example
    -------
    >>> grid = GridLayoutManager(columns=4, cell_width=100, cell_height=40)
    >>> p = Patcher(layout=grid)
    >>> for i in range(8):
    ...     p.add(f'obj{i}')  # Creates 2 rows of 4 objects

    Parameters
    ----------
    columns : int
        Number of columns before wrapping to next row (default: 4)
    cell_width : int
        Width of each grid cell (default: 100)
    cell_height : int
        Height of each grid cell (default: 40)
    margin : int
        Margin from canvas edge (default: 25)
    """

    def __init__(
        self,
        columns: int = 4,
        cell_width: int = 100,
        cell_height: int = 40,
        margin: int = DEFAULT_MARGIN,
    ) -> None:
        super().__init__(default_margin=margin)
        self.columns = columns
        self.cell_width = cell_width
        self.cell_height = cell_height
        self.node_count = 0

    def reset(self) -> None:
        """Reset layout state."""
        super().reset()
        self.node_count = 0

    def compute_position(
        self, new_row: float, new_col: float, x_pos: int = -1, y_pos: int = -1
    ) -> Tuple[int, int]:
        """Compute grid position, ignoring new_row/new_col parameters."""
        # Absolute positioning still works
        if x_pos >= 0 and y_pos >= 0:
            return (x_pos, y_pos)

        col = self.node_count % self.columns
        row = self.node_count // self.columns
        return (
            self.default_margin + col * self.cell_width,
            self.default_margin + row * self.cell_height,
        )

    def register_node(self, node: Node, new_row: float, new_col: float, was_absolute: bool) -> None:
        """Register node and increment counter."""
        super().register_node(node, new_row, new_col, was_absolute)
        if not was_absolute:
            self.node_count += 1


class Patcher:
    """Represents a PureData patch, stores its nodes and connections.

    Example
    -------
    >>> p = Patcher('my-patch.pd')
    >>> osc = p.add('osc~ 440')
    >>> gain = p.add('*~ 0.5')
    >>> dac = p.add('dac~')
    >>> p.link(osc, gain)
    >>> p.link(gain, dac)
    >>> p.link(gain, dac, inlet=1)  # stereo
    >>> p.save()

    Attributes
    ----------
    filename : Path or None
        Default filename for save()
    nodes : list of Node
        All nodes in the patch
    connections : list of Connection
        All connections between nodes
    layout : LayoutManager
        Manages automatic element positioning
    """

    filename: Optional[Path]
    nodes: List[Node]
    connections: List[Connection]
    layout: LayoutManager
    validate_links: bool
    registry: Optional[ObjectRegistry]

    def __init__(
        self,
        filename: Optional[Union[str, Path]] = None,
        layout: Optional[LayoutManager] = None,
        *,
        validate_links: bool = True,
        registry: Optional[ObjectRegistry] = None,
        canvas_x: int = CANVAS_X,
        canvas_y: int = CANVAS_Y,
        canvas_width: int = CANVAS_WIDTH,
        canvas_height: int = CANVAS_HEIGHT,
        font_size: int = CANVAS_FONT_SIZE,
        nudge_comments: bool = False,
    ) -> None:
        """Initialize a new patch.

        Parameters
        ----------
        filename : str or Path, optional
            Default filename for save(), stored as a ``Path``. Can be
            overridden in save().
        layout : LayoutManager, optional
            Custom layout manager. If None, creates a default LayoutManager.
        validate_links : bool, optional
            When True (default), ``link()`` raises ``PdConnectionError`` for an
            outlet or inlet index outside the node's known range. Set False to
            warn instead. Reading an existing patch uses False, because the
            object registry cannot know the arity of externals, abstractions,
            or objects it has no entry for, and a patch that PureData accepts
            must still be representable.
        registry : mapping, optional
            Extra ``name -> (num_inlets, num_outlets)`` entries consulted by
            ``add()`` for objects the built-in registry does not know, such as
            the result of ``discover_externals()``.
        canvas_x, canvas_y : int, optional
            Window position written on the ``#N canvas`` line.
        canvas_width, canvas_height : int, optional
            Window size written on the ``#N canvas`` line.
        font_size : int, optional
            Patch font size written on the ``#N canvas`` line (default: 10).
        nudge_comments : bool, optional
            Experimental. When True, a comment whose left edge a cord crosses
            is written further right, clear of the cord, in this patch and its
            subpatches. Node positions are not changed. Default False.
        """
        self.filename = Path(filename) if filename is not None else None
        self.nodes = []
        self.connections = []
        self.layout = layout if layout is not None else LayoutManager()
        self.validate_links = validate_links
        self.registry = registry
        self.canvas_x = canvas_x
        self.canvas_y = canvas_y
        self.canvas_width = canvas_width
        self.canvas_height = canvas_height
        self.font_size = font_size
        self.nudge_comments = nudge_comments
        self._node_positions: Dict[int, int] = {}
        # Statements above the #N canvas line (#N struct and friends), carried
        # verbatim so a parsed patch writes back what it read.
        self.preamble: List[str] = []
        # Nodes whose x the caller set. Subpatch I/O ordering may reposition
        # the others; it must never move one the caller placed.
        self._explicit_x: Set[int] = set()

    @property
    def row_head(self) -> Optional[Node]:
        """First node of current row."""
        return self.layout.row_head

    @row_head.setter
    def row_head(self, value: Optional[Node]) -> None:
        self.layout.row_head = value

    @property
    def row_tail(self) -> Optional[Node]:
        """Last node of current row."""
        return self.layout.row_tail

    @row_tail.setter
    def row_tail(self, value: Optional[Node]) -> None:
        self.layout.row_tail = value

    def _register(self, node: Node, pos_update: Optional[Callable[[Node], None]] = None) -> None:
        """Add *node* to the patch and update layout state.

        Every ``add_*`` method funnels through here, which gives subclasses a
        single place to inspect or reject nodes. ``HeavyPatcher`` uses it to
        enforce the hvcc object subset across all of them rather than only
        ``add()``.

        Parameters
        ----------
        node : Node
            The node to add.
        pos_update : callable, optional
            Layout callback returned by ``_resolve_position()``. Omitted for
            hidden nodes that take no part in layout.
        """
        self._admit(node)
        self._node_positions[id(node)] = len(self.nodes)
        self.nodes.append(node)
        if pos_update is not None:
            pos_update(node)

    def _admit(self, node: Node) -> None:
        """Raise if *node* may not enter this patch. Called for every node added
        or swapped in; ``HeavyPatcher`` overrides it to enforce the hvcc subset."""

    def _resolve_position(
        self, x_pos: int, y_pos: int, new_row: float, new_col: float
    ) -> Tuple[int, int, Callable[[Node], None]]:
        """Resolve position for a new element."""
        was_absolute = x_pos >= 0 and y_pos >= 0
        x_was_given = x_pos >= 0
        computed_x, computed_y = self.layout.compute_position(new_row, new_col, x_pos, y_pos)

        def position_update(node: Node) -> None:
            self.layout.register_node(node, new_row, new_col, was_absolute)
            if x_was_given:
                self._explicit_x.add(id(node))

        return (computed_x, computed_y, position_update)

    def add(
        self,
        text: str,
        *,
        source_path: Optional[str] = None,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        num_inlets: Optional[int] = None,
        num_outlets: Optional[int] = None,
        escaped: bool = False,
    ) -> Obj:
        """Add an object to the patch.

        Parameters
        ----------
        text : str
            The object text (e.g., 'osc~ 440', 'dac~', '+')

        source_path : str, optional
            Path to an abstraction's .pd file. When provided, creates
            an ``Abstraction`` instead of a plain ``Obj`` and infers
            inlet/outlet counts from the file (unless overridden).

        new_row : float, optional
            0 to continue current row, 1 to start new row (default).
            Values > 1 add extra top margin.

        new_col : float, optional
            0 to continue from last object, values > 0 add left margin.

        x_pos : int, optional
            Absolute x position. Overrides new_row/new_col if >= 0.

        y_pos : int, optional
            Absolute y position. Overrides new_row/new_col if >= 0.

        num_inlets : int, optional
            Number of inlets for connection validation.

        num_outlets : int, optional
            Number of outlets for connection validation.

        escaped : bool, optional
            Set True when *text* is already in PureData's escaped form, e.g.
            text taken from a parsed patch. Prevents double-escaping.

        Returns
        -------
        Obj
            The created object (or ``Abstraction`` if *source_path* given)

        Example
        -------
        >>> p = Patcher()
        >>> osc = p.add('osc~ 440')
        >>> dac = p.add('dac~')
        >>> p.link(osc, dac)
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = self._make_obj(text, x_pos, y_pos, source_path, num_inlets, num_outlets, escaped)
        self._register(node, pos_update)
        return node

    def _make_obj(
        self,
        text: str,
        x_pos: int,
        y_pos: int,
        source_path: Optional[str] = None,
        num_inlets: Optional[int] = None,
        num_outlets: Optional[int] = None,
        escaped: bool = False,
    ) -> Obj:
        """Build an ``Obj`` or ``Abstraction`` with its port counts and types filled in."""
        if source_path is not None:
            return self._make_abstraction(
                text, x_pos, y_pos, source_path, num_inlets, num_outlets, escaped
            )
        node = Obj(x_pos, y_pos, text, num_inlets, num_outlets, escaped=escaped)
        # Auto-fill inlet/outlet counts from registry if not explicitly given
        if num_inlets is None or num_outlets is None:
            reg_in, reg_out = lookup_object_io(text, self.registry)
            if num_inlets is None:
                node.num_inlets = reg_in
            if num_outlets is None:
                node.num_outlets = reg_out
        node.signal_inlets, node.signal_outlets = lookup_signal_ports(text)
        return node

    def _make_abstraction(
        self,
        text: str,
        x_pos: int,
        y_pos: int,
        source_path: Optional[str],
        num_inlets: Optional[int],
        num_outlets: Optional[int],
        escaped: bool = False,
    ) -> "Abstraction":
        """Build an ``Abstraction``, reading missing counts from *source_path* or
        the registry. Port types come from the file, and only when no count was
        given, since given counts may not describe it."""
        signal: Tuple[Optional[FrozenSet[int]], Optional[FrozenSet[int]]] = (None, None)
        if num_inlets is None or num_outlets is None:
            inferred_in: Optional[int] = None
            inferred_out: Optional[int] = None
            if source_path is not None:
                inferred_in, inferred_out, *ports = _infer_abstraction_ports(source_path)
                if num_inlets is None and num_outlets is None:
                    signal = (ports[0], ports[1])
            elif self.registry is not None:
                name = (text.split() or [""])[0]
                inferred_in, inferred_out = self.registry.get(name, (None, None))
            if num_inlets is None:
                num_inlets = inferred_in
            if num_outlets is None:
                num_outlets = inferred_out
        node = Abstraction(
            x_pos, y_pos, text, num_inlets, num_outlets, source_path, escaped=escaped
        )
        node.signal_inlets, node.signal_outlets = signal
        return node

    def add_msg(
        self,
        text: str,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        escaped: bool = False,
    ) -> Msg:
        """Add a message box to the patch.

        Parameters
        ----------
        text : str
            The message content
        escaped : bool, optional
            Set True when *text* is already in PureData's escaped form, e.g.
            text taken from a parsed patch. Prevents double-escaping.

        Returns
        -------
        Msg
            The created message box
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = Msg(x_pos, y_pos, text, escaped=escaped)
        self._register(node, pos_update)
        return node

    def add_comment(
        self,
        text: str,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        escaped: bool = False,
    ) -> Comment:
        """Add a comment to the patch.

        Parameters
        ----------
        text : str
            The comment text. Semicolons and commas are escaped, so they
            display as written rather than ending the statement.
        escaped : bool, optional
            Set True when *text* is already in PureData's escaped form.

        Returns
        -------
        Comment
            The created comment

        Example
        -------
        >>> p = Patcher()
        >>> p.add_comment('gain stage; adjust to taste')
        Comment(25, 25, 'gain stage \\\\;  adjust to taste')
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = Comment(x_pos, y_pos, text, escaped=escaped)
        self._register(node, pos_update)
        return node

    def add_float(
        self,
        *,
        width: int = 5,
        lower_limit: float = 0,
        upper_limit: float = 0,
        label_pos: int = 0,
        label: str = "-",
        receive: str = "-",
        send: str = "-",
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
    ) -> Float:
        """Add a number box (floatatom) to the patch.

        Parameters
        ----------
        width : int
            Display width in characters (default: 5)
        lower_limit : int
            Minimum value (0 = no limit)
        upper_limit : int
            Maximum value (0 = no limit)
        label_pos : int
            Label placement: 0=left, 1=right, 2=top, 3=bottom
        label : str
            Label text (default: '-' for none)
        receive : str
            Receive symbol for wireless input
        send : str
            Send symbol for wireless output

        Returns
        -------
        Float
            The created number box
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = Float(
            x_pos,
            y_pos,
            width=width,
            lower_limit=lower_limit,
            upper_limit=upper_limit,
            label_pos=label_pos,
            label=label,
            receive=receive,
            send=send,
        )
        self._register(node, pos_update)
        return node

    def add_subpatch(
        self,
        name: str,
        src: "Patcher",
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        num_inlets: Optional[int] = None,
        num_outlets: Optional[int] = None,
        canvas_width: int = SUBPATCH_CANVAS_WIDTH,
        canvas_height: int = SUBPATCH_CANVAS_HEIGHT,
        inherit_layout: bool = False,
        graph_on_parent: bool = False,
        hide_name: bool = False,
        gop_width: int = 85,
        gop_height: int = 60,
        is_graph: bool = False,
        gop_rect: Tuple[float, float, float, float] = (0, 1, 1, 0),
        gop_margins: Optional[Tuple[int, int]] = (0, 0),
        canvas_x: int = 0,
        canvas_y: int = 0,
        canvas_name: str = "(subpatch)",
        canvas_font_size: int = 10,
        open_on_load: int = 0,
        restore_kind: Optional[str] = None,
    ) -> Subpatch:
        """Add a subpatch to the patch.

        Parameters
        ----------
        name : str
            The subpatch name (displayed as 'pd <name>')

        src : Patcher
            The inner patch with its own coordinate system.

        num_inlets : int, optional
            Number of inlets (should match 'inlet' objects in src)

        num_outlets : int, optional
            Number of outlets (should match 'outlet' objects in src)

        canvas_width : int, optional
            Width of the subpatch's inner canvas (default: 300)

        canvas_height : int, optional
            Height of the subpatch's inner canvas (default: 180)

        inherit_layout : bool, optional
            If True, copy this patch's layout settings to inner patch.

        graph_on_parent : bool, optional
            If True, GUI elements inside the subpatch are visible in the
            parent patch (default: False)

        hide_name : bool, optional
            If True, hide the subpatch name when graph_on_parent is enabled
            (default: False)

        gop_width : int, optional
            Width of the graph-on-parent viewport (default: 85)

        gop_height : int, optional
            Height of the graph-on-parent viewport (default: 60)

        is_graph : bool, optional
            If True, close the canvas with ``#X restore <x> <y> graph;`` --
            the form PureData uses for an array canvas (default: False)

        Returns
        -------
        Subpatch
            The created subpatch

        Example
        -------
        >>> inner = Patcher()
        >>> inlet = inner.add('inlet')
        >>> gain = inner.add('*~ 0.5')
        >>> inner.link(inlet, gain)
        >>> outlet = inner.add('outlet~')
        >>> inner.link(gain, outlet)
        >>>
        >>> parent = Patcher()
        >>> osc = parent.add('osc~ 440')
        >>> sp = parent.add_subpatch('gain', inner, num_inlets=1, num_outlets=1)
        >>> parent.link(osc, sp)
        """
        if inherit_layout:
            src.layout.default_margin = self.layout.default_margin
            src.layout.row_height = self.layout.row_height
            src.layout.column_width = self.layout.column_width

        # Port types can only be read from the inner patch when the counts are too.
        infer_signal = num_inlets is None and num_outlets is None
        # Auto-infer inlet/outlet counts from inner patch objects
        if num_inlets is None:
            num_inlets = sum(
                1
                for n in src.nodes
                if isinstance(n, Obj)
                and n.parameters["text"].split()[:1] in (["inlet"], ["inlet~"])
            )
        if num_outlets is None:
            num_outlets = sum(
                1
                for n in src.nodes
                if isinstance(n, Obj)
                and n.parameters["text"].split()[:1] in (["outlet"], ["outlet~"])
            )

        _order_subpatch_io(src)
        _warn_on_ambiguous_subpatch_io(src, name)
        signal_ports = _subpatch_signal_ports(src) if infer_signal else (None, None)

        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = Subpatch(
            x_pos,
            y_pos,
            name,
            src,
            num_inlets,
            num_outlets,
            canvas_width,
            canvas_height,
            graph_on_parent=graph_on_parent,
            hide_name=hide_name,
            gop_width=gop_width,
            gop_height=gop_height,
            is_graph=is_graph,
            gop_rect=gop_rect,
            gop_margins=gop_margins,
            canvas_x=canvas_x,
            canvas_y=canvas_y,
            canvas_name=canvas_name,
            canvas_font_size=canvas_font_size,
            open_on_load=open_on_load,
            restore_kind=restore_kind,
        )
        node.signal_inlets, node.signal_outlets = signal_ports
        self._register(node, pos_update)
        return node

    def add_abstraction(
        self,
        text: str,
        *,
        source_path: Optional[str] = None,
        num_inlets: Optional[int] = None,
        num_outlets: Optional[int] = None,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
    ) -> Abstraction:
        """Add an abstraction reference (external .pd file) to the patch.

        Parameters
        ----------
        text : str
            The abstraction text (e.g., ``'my-synth 440 0.5'``)

        source_path : str, optional
            Path to the .pd file. If provided and num_inlets/num_outlets
            are not specified, inlet/outlet counts will be inferred from
            the file contents.

        num_inlets : int, optional
            Number of inlets. If None, inferred from *source_path* when given,
            else looked up in the patch's ``registry``. Otherwise left unknown,
            so connection validation is skipped for this node.

        num_outlets : int, optional
            Number of outlets. Same rules as *num_inlets*.

        Returns
        -------
        Abstraction
            The created abstraction reference
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = self._make_abstraction(text, x_pos, y_pos, source_path, num_inlets, num_outlets)
        self._register(node, pos_update)
        return node

    def add_array(
        self, name: str, length: int, element_type: str = "float", save_flag: int = 0
    ) -> Array:
        """Declare an array in the subpatch.

        Parameters
        ----------
        name : str
            the subpatch name

        length : int
            the array length

        element_type : str
            the array's data type (default ``'float'``)

        save_flag : int
            whether PureData saves the contents with the patch (default 0)

        Returns
        -------
        node : Array
            The created array

        Notes
        -----
        The array will not have a graph.
        """
        node = Array(name, length, element_type, save_flag)
        self._register(node)
        return node

    def add_bang(
        self,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        size: int = IEM_DEFAULT_SIZE,
        hold: int = 250,
        interrupt: int = 50,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 17,
        label_y: int = 7,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
    ) -> Bang:
        """Create a bang button and add it to the patch.

        Parameters
        ----------
        size : int
            Width and height in pixels (default: 15)

        init : int
            If 1, send bang on load (default: 0)

        send : str
            Send symbol for wireless connection

        receive : str
            Receive symbol for wireless connection

        label : str
            Label text displayed next to the button

        Returns
        -------
        node : Bang
            The created bang button
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = Bang(
            x_pos,
            y_pos,
            size=size,
            hold=hold,
            interrupt=interrupt,
            init=init,
            send=send,
            receive=receive,
            label=label,
            label_x=label_x,
            label_y=label_y,
            font=font,
            font_size=font_size,
            bg_color=bg_color,
            fg_color=fg_color,
            label_color=label_color,
        )
        self._register(node, pos_update)
        return node

    def add_toggle(
        self,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        size: int = IEM_DEFAULT_SIZE,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 17,
        label_y: int = 7,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: int = 0,
        default_value: int = 1,
    ) -> Toggle:
        """Create a toggle button and add it to the patch.

        Parameters
        ----------
        size : int
            Width and height in pixels (default: 15)

        init : int
            If 1, output init_value on load (default: 0)

        default_value : int
            Value when toggled on (default: 1)

        Returns
        -------
        node : Toggle
            The created toggle button
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = Toggle(
            x_pos,
            y_pos,
            size=size,
            init=init,
            send=send,
            receive=receive,
            label=label,
            label_x=label_x,
            label_y=label_y,
            font=font,
            font_size=font_size,
            bg_color=bg_color,
            fg_color=fg_color,
            label_color=label_color,
            init_value=init_value,
            default_value=default_value,
        )
        self._register(node, pos_update)
        return node

    def add_symbol(
        self,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        width: int = 10,
        lower_limit: float = 0,
        upper_limit: float = 0,
        label_pos: int = 0,
        label: str = "-",
        send: str = "-",
        receive: str = "-",
    ) -> Symbol:
        """Create a symbol input box and add it to the patch.

        Parameters
        ----------
        width : int
            Width in characters (default: 10)

        Returns
        -------
        node : Symbol
            The created symbol box
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = Symbol(
            x_pos,
            y_pos,
            width=width,
            lower_limit=lower_limit,
            upper_limit=upper_limit,
            label_pos=label_pos,
            label=label,
            send=send,
            receive=receive,
        )
        self._register(node, pos_update)
        return node

    def add_numberbox(
        self,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        width: int = 5,
        height: int = 14,
        min_val: float = -1e37,
        max_val: float = 1e37,
        log_flag: int = 0,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 0,
        label_y: int = -8,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: float = 0,
        log_height: int = 256,
    ) -> NumberBox:
        """Create an IEM number box and add it to the patch.

        Unlike floatatom, nbx supports logarithmic scaling and more appearance options.

        Parameters
        ----------
        width : int
            Width in characters (default: 5)

        height : int
            Height in pixels (default: 14)

        min_val : float
            Minimum value

        max_val : float
            Maximum value

        Returns
        -------
        node : NumberBox
            The created number box
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = NumberBox(
            x_pos,
            y_pos,
            width=width,
            height=height,
            min_val=min_val,
            max_val=max_val,
            log_flag=log_flag,
            init=init,
            send=send,
            receive=receive,
            label=label,
            label_x=label_x,
            label_y=label_y,
            font=font,
            font_size=font_size,
            bg_color=bg_color,
            fg_color=fg_color,
            label_color=label_color,
            init_value=init_value,
            log_height=log_height,
        )
        self._register(node, pos_update)
        return node

    def add_vslider(
        self,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        width: int = 15,
        height: int = 128,
        min_val: float = 0,
        max_val: float = 127,
        log_flag: int = 0,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 0,
        label_y: int = -9,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: float = 0,
        steady: int = 1,
    ) -> VSlider:
        """Create a vertical slider and add it to the patch.

        Parameters
        ----------
        width : int
            Width in pixels (default: 15)

        height : int
            Height in pixels (default: 128)

        min_val : float
            Minimum output value (default: 0)

        max_val : float
            Maximum output value (default: 127)

        Returns
        -------
        node : VSlider
            The created vertical slider
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = VSlider(
            x_pos,
            y_pos,
            width=width,
            height=height,
            min_val=min_val,
            max_val=max_val,
            log_flag=log_flag,
            init=init,
            send=send,
            receive=receive,
            label=label,
            label_x=label_x,
            label_y=label_y,
            font=font,
            font_size=font_size,
            bg_color=bg_color,
            fg_color=fg_color,
            label_color=label_color,
            init_value=init_value,
            steady=steady,
        )
        self._register(node, pos_update)
        return node

    def add_hslider(
        self,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        width: int = 128,
        height: int = 15,
        min_val: float = 0,
        max_val: float = 127,
        log_flag: int = 0,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = -2,
        label_y: int = -8,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: float = 0,
        steady: int = 1,
    ) -> HSlider:
        """Create a horizontal slider and add it to the patch.

        Parameters
        ----------
        width : int
            Width in pixels (default: 128)

        height : int
            Height in pixels (default: 15)

        min_val : float
            Minimum output value (default: 0)

        max_val : float
            Maximum output value (default: 127)

        Returns
        -------
        node : HSlider
            The created horizontal slider
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = HSlider(
            x_pos,
            y_pos,
            width=width,
            height=height,
            min_val=min_val,
            max_val=max_val,
            log_flag=log_flag,
            init=init,
            send=send,
            receive=receive,
            label=label,
            label_x=label_x,
            label_y=label_y,
            font=font,
            font_size=font_size,
            bg_color=bg_color,
            fg_color=fg_color,
            label_color=label_color,
            init_value=init_value,
            steady=steady,
        )
        self._register(node, pos_update)
        return node

    def add_vradio(
        self,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        size: int = 15,
        new_old: int = 0,
        number: int = 8,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 0,
        label_y: int = -8,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: int = 0,
    ) -> VRadio:
        """Create vertical radio buttons and add to the patch.

        Parameters
        ----------
        size : int
            Size of each button in pixels (default: 15)

        number : int
            Number of buttons (default: 8)

        Returns
        -------
        node : VRadio
            The created vertical radio buttons
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = VRadio(
            x_pos,
            y_pos,
            size=size,
            new_old=new_old,
            number=number,
            init=init,
            send=send,
            receive=receive,
            label=label,
            label_x=label_x,
            label_y=label_y,
            font=font,
            font_size=font_size,
            bg_color=bg_color,
            fg_color=fg_color,
            label_color=label_color,
            init_value=init_value,
        )
        self._register(node, pos_update)
        return node

    def add_hradio(
        self,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        size: int = 15,
        new_old: int = 0,
        number: int = 8,
        init: int = 0,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 0,
        label_y: int = -8,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        fg_color: IemColor = IEM_FG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        init_value: int = 0,
    ) -> HRadio:
        """Create horizontal radio buttons and add to the patch.

        Parameters
        ----------
        size : int
            Size of each button in pixels (default: 15)

        number : int
            Number of buttons (default: 8)

        Returns
        -------
        node : HRadio
            The created horizontal radio buttons
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = HRadio(
            x_pos,
            y_pos,
            size=size,
            new_old=new_old,
            number=number,
            init=init,
            send=send,
            receive=receive,
            label=label,
            label_x=label_x,
            label_y=label_y,
            font=font,
            font_size=font_size,
            bg_color=bg_color,
            fg_color=fg_color,
            label_color=label_color,
            init_value=init_value,
        )
        self._register(node, pos_update)
        return node

    def add_canvas(
        self,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        size: int = 15,
        width: int = 100,
        height: int = 60,
        send: str = "empty",
        receive: str = "empty",
        label: str = "empty",
        label_x: int = 20,
        label_y: int = 12,
        font: int = 0,
        font_size: int = 14,
        bg_color: IemColor = -233017,
        label_color: IemColor = IEM_LABEL_COLOR,
    ) -> Canvas:
        """Create a canvas/background rectangle and add to the patch.

        Canvas objects are purely visual - useful for organizing patches
        with colored backgrounds and labels.

        Parameters
        ----------
        width : int
            Width in pixels (default: 100)

        height : int
            Height in pixels (default: 60)

        label : str
            Text displayed on the canvas

        bg_color : int
            Background color as PureData color value

        Returns
        -------
        node : Canvas
            The created canvas
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = Canvas(
            x_pos,
            y_pos,
            size=size,
            width=width,
            height=height,
            send=send,
            receive=receive,
            label=label,
            label_x=label_x,
            label_y=label_y,
            font=font,
            font_size=font_size,
            bg_color=bg_color,
            label_color=label_color,
        )
        self._register(node, pos_update)
        return node

    def add_vu(
        self,
        *,
        new_row: float = 1,
        new_col: float = 0,
        x_pos: int = -1,
        y_pos: int = -1,
        width: int = 15,
        height: int = 120,
        receive: str = "empty",
        label: str = "empty",
        label_x: int = -1,
        label_y: int = -8,
        font: int = 0,
        font_size: int = 10,
        bg_color: IemColor = IEM_BG_COLOR,
        label_color: IemColor = IEM_LABEL_COLOR,
        scale: int = 1,
    ) -> VU:
        """Create a VU meter and add to the patch.

        VU meters display audio levels. They have 2 inlets:
        - Inlet 0: RMS level
        - Inlet 1: Peak level

        Parameters
        ----------
        width : int
            Width in pixels (default: 15)

        height : int
            Height in pixels (default: 120)

        Returns
        -------
        node : VU
            The created VU meter
        """
        x_pos, y_pos, pos_update = self._resolve_position(x_pos, y_pos, new_row, new_col)
        node = VU(
            x_pos,
            y_pos,
            width=width,
            height=height,
            receive=receive,
            label=label,
            label_x=label_x,
            label_y=label_y,
            font=font,
            font_size=font_size,
            bg_color=bg_color,
            label_color=label_color,
            scale=scale,
        )
        self._register(node, pos_update)
        return node

    def link(
        self,
        source: Union[Node, "Node.Outlet"],
        sink: Node,
        outlet: int = 0,
        inlet: int = 0,
    ) -> None:
        """Connect source's outlet to sink's inlet.

        Parameters
        ----------
        source : Node or Node.Outlet
            The source node (signal flows from here). If a Node.Outlet is
            passed, its index is used as the outlet and the owner as source.
        sink : Node
            The sink node (signal flows to here)
        outlet : int, optional
            Index of the source's outlet (default: 0). Ignored if source
            is a Node.Outlet.
        inlet : int, optional
            Index of the sink's inlet (default: 0)

        Raises
        ------
        NodeNotFoundError
            If source or sink is not in this patch
        PdConnectionError
            If an index is negative, or an endpoint is a statement rather than
            an object; both regardless of ``validate_links``. While
            ``validate_links`` is True, also if an index exceeds the node's
            known I/O count, or a signal outlet feeds a control-only inlet.

        Example
        -------
        >>> p = Patcher()
        >>> osc = p.add('osc~ 440')
        >>> dac = p.add('dac~')
        >>> p.link(osc, dac)           # connect osc outlet 0 -> dac inlet 0
        >>> p.link(osc[0], dac)        # same as above using Outlet syntax
        >>> p.link(osc, dac, inlet=1)  # connect osc outlet 0 -> dac inlet 1 (stereo)
        """
        if isinstance(source, Node.Outlet):
            outlet = source.index
            source = source.owner
        self._index_of(source, "Source")
        self._index_of(sink, "Sink")
        self._check_link(source, outlet, sink, inlet)
        self.connections.append(Connection(source, outlet, sink, inlet))

    def unlink(
        self,
        source: Union[Node, "Node.Outlet"],
        sink: Node,
        outlet: int = 0,
        inlet: int = 0,
    ) -> None:
        """Remove the connection from source's outlet to sink's inlet.

        Takes the same arguments as ``link()``. Duplicates of the connection
        are removed with it.

        Raises
        ------
        PdConnectionError
            If no such connection exists.
        """
        if isinstance(source, Node.Outlet):
            outlet = source.index
            source = source.owner
        target = Connection(source, outlet, sink, inlet)
        kept = [c for c in self.connections if c != target]
        if len(kept) == len(self.connections):
            raise PdConnectionError(f"No connection {target!r} in patch")
        self.connections = kept

    def remove(self, node: Node) -> None:
        """Remove *node* and every connection to or from it.

        Raises
        ------
        NodeNotFoundError
            If *node* is not in this patch.
        """
        self._index_of(node, "Removed")
        self._remove_nodes({id(node)})

    def replace(self, old: Node, text: str, *, escaped: bool = False) -> Obj:
        """Swap *old* for a new object box, keeping its position and connections.

        Each kept connection is checked against the new object's ports, as
        ``link()`` would check it. On error nothing changes.

        Parameters
        ----------
        old : Node
            The node to replace.
        text : str
            Object text for the replacement, e.g. ``'phasor~ 440'``.
        escaped : bool, optional
            Set True when *text* is already in PureData's escaped form.

        Returns
        -------
        Obj
            The new node, at *old*'s place in the node list.

        Raises
        ------
        NodeNotFoundError
            If *old* is not in this patch.
        PdConnectionError
            If a kept connection does not fit the new object, while
            ``validate_links`` is True.
        """
        index = self._index_of(old, "Replaced")
        x_pos, y_pos = old.parameters.get("x_pos", 0), old.parameters.get("y_pos", 0)
        new = self._make_obj(text, x_pos, y_pos, escaped=escaped)
        self._admit(new)

        def swap(node: Node) -> Node:
            return new if node is old else node

        rewired = [
            Connection(swap(c.source), c.outlet_index, swap(c.sink), c.inlet_index)
            for c in self.connections
        ]
        for c in rewired:
            if c.source is new or c.sink is new:
                self._check_link(c.source, c.outlet_index, c.sink, c.inlet_index)

        self.nodes[index] = new
        self.connections = rewired
        self._node_positions.pop(id(old), None)
        self._node_positions[id(new)] = index
        if id(old) in self._explicit_x:
            self._explicit_x.add(id(new))
        if self.layout.row_head is old:
            self.layout.row_head = new
        if self.layout.row_tail is old:
            self.layout.row_tail = new
        return new

    def find(self, match: Union[str, Callable[[Node], bool]]) -> List[Node]:
        """Return the nodes whose ``pd_class_name`` equals *match*, or for which
        *match* returns True."""
        if isinstance(match, str):
            return [n for n in self.nodes if n.pd_class_name == match]
        return [n for n in self.nodes if match(n)]

    def _check_link(self, source: Node, outlet: int, sink: Node, inlet: int) -> None:
        """Raise or warn, per ``validate_links``, if the connection cannot work."""
        if outlet < 0:
            raise PdConnectionError(f"Outlet index must be non-negative, got {outlet}")
        if inlet < 0:
            raise PdConnectionError(f"Inlet index must be non-negative, got {inlet}")
        for node in (source, sink):
            if not node.occupies_connect_index:
                raise PdConnectionError(f"{node!r} is not an object and cannot be connected")

        if source.num_outlets is not None and outlet >= source.num_outlets:
            self._reject_link(
                f"Outlet index {outlet} out of range for {source!r} "
                f"(has {source.num_outlets} outlet{'s' if source.num_outlets != 1 else ''})"
            )
        if sink.num_inlets is not None and inlet >= sink.num_inlets:
            self._reject_link(
                f"Inlet index {inlet} out of range for {sink!r} "
                f"(has {sink.num_inlets} inlet{'s' if sink.num_inlets != 1 else ''})"
            )
        mismatch = _signal_mismatch(source, outlet, sink, inlet)
        if mismatch is not None:
            self._reject_link(mismatch)

    def _connect_indices(self) -> Dict[int, int]:
        """Map ``id(node)`` to its ``#X connect`` index.

        ``#X declare``, ``#A`` array data and other statements sit in the node
        list without taking an index, so the index is not the list position.
        """
        indices: Dict[int, int] = {}
        for node in self.nodes:
            if node.occupies_connect_index:
                indices[id(node)] = len(indices)
        return indices

    def _connect_tuples(self) -> List[Tuple[int, int, int, int]]:
        """The connections as ``#X connect`` fields.

        Raises
        ------
        NodeNotFoundError
            If a connection names a node that is no longer in the patch.
        """
        indices = self._connect_indices()
        result = []
        for c in self.connections:
            for node in (c.source, c.sink):
                if id(node) not in indices:
                    raise NodeNotFoundError(f"Connection endpoint {node!r} not found in patch")
            source, sink = indices[id(c.source)], indices[id(c.sink)]
            result.append((source, c.outlet_index, sink, c.inlet_index))
        return result

    def add_raw(self, text: str, is_object: bool = False, after_connections: bool = False) -> Raw:
        """Append a statement the builder does not model, written back verbatim.

        Parameters
        ----------
        text : str
            The statement without its trailing semicolon.
        is_object : bool
            Whether PureData counts it as an object, and so whether it takes a
            ``#X connect`` index.
        """
        node = Raw(text, is_object)
        node.after_connections = after_connections
        self._register(node)
        return node

    def add_declare(self, declare: PdDeclare, after_connections: bool = False) -> Declare:
        """Append a ``#X declare`` statement, written back verbatim."""
        node = Declare(declare)
        node.after_connections = after_connections
        self._register(node)
        return node

    def add_coords(self, coords: PdCoords, after_connections: bool = False) -> Coords:
        """Append an ``#X coords`` statement no subpatch consumed."""
        node = Coords(coords)
        node.after_connections = after_connections
        self._register(node)
        return node

    def _index_of(self, node: Node, role: str) -> int:
        """Return *node*'s position in ``self.nodes``.

        Backed by an ``id()`` cache so that building a large patch is linear
        rather than quadratic -- a plain ``list.index()`` per ``link()`` call
        made construction O(n^2). The cached position is verified against the
        live list before use and rebuilt on a miss, so the cache stays correct
        even when ``self.nodes`` is manipulated directly.

        Raises
        ------
        NodeNotFoundError
            If *node* is not in this patch.
        """
        key = id(node)
        cached = self._node_positions.get(key)
        if cached is not None and cached < len(self.nodes) and self.nodes[cached] is node:
            return cached

        self._node_positions = {id(n): i for i, n in enumerate(self.nodes)}
        index = self._node_positions.get(key)
        if index is None:
            raise NodeNotFoundError(f"{role} node {node!r} not found in patch")
        return index

    def _reject_link(self, message: str) -> None:
        """Raise or warn about an out-of-range connection, per ``validate_links``."""
        if self.validate_links:
            raise PdConnectionError(message)
        # caller -> link() or replace() -> _check_link() -> here
        warnings.warn(message, PdConnectionWarning, stacklevel=4)

    # Alias for symmetry with add_* methods
    add_link = link

    def __str__(self) -> str:
        preamble = "".join(f"{line};\n" for line in self.preamble)
        canvas = (
            f"#N canvas {self.canvas_x} {self.canvas_y} "
            f"{self.canvas_width} {self.canvas_height} {self.font_size};\n"
        )
        shifts = self._comment_shifts(self.font_size) if self.nudge_comments else {}
        return f"{preamble}{canvas}{self._subpatch_str(shifts).rstrip()}"

    def __repr__(self) -> str:
        return f"Patcher(nodes={len(self.nodes)}, connections={len(self.connections)})"

    def _subpatch_str(self, shifts: Optional[Dict[int, int]] = None) -> str:
        """Internal: generate string for patch contents.

        A statement read from after the ``#X connect`` block goes back there.
        PureData writes canvas properties such as ``#X coords`` below the
        connections, and moving one above them changes the file it wrote.
        *shifts* maps ``id(comment)`` to the x to write it at.
        """
        shifts = shifts or {}

        def render(n: Node) -> str:
            if isinstance(n, Subpatch):
                return n._render(shifts)
            if id(n) in shifts:
                moved = copy.copy(n)
                moved.parameters = {**n.parameters, "x_pos": shifts[id(n)]}
                return str(moved)
            return str(n)

        nodes_str = "".join(render(n) for n in self.nodes if not n.after_connections)
        connections_str = "".join(
            f"#X connect {src} {outlet} {sink} {inlet};\n"
            for src, outlet, sink, inlet in self._connect_tuples()
        )
        trailing_str = "".join(render(n) for n in self.nodes if n.after_connections)
        return f"{nodes_str}{connections_str}{trailing_str}"

    def _comment_shifts(self, font_size: int) -> Dict[int, int]:
        """x positions that clear each comment's left edge of cords.

        A cord counts when, within the comment's height, it passes between
        ``COMMENT_CLEARANCE`` px left of the comment and one character into
        it. Such a comment moves right of the cord, repeatedly if the move
        lands on another. Cords crossing a comment further right are left
        alone. Recurses into subpatches; *font_size* is the top patch's, which
        PureData uses for every canvas in the file.
        """
        char_w, line_h = _font_metrics(font_size)
        segs = []
        for c in self.connections:
            sx, sy = c.source.position
            segs.append((
                _port_x(c.source, c.outlet_index, c.source.num_outlets),
                sy + c.source.dimensions[1],
                _port_x(c.sink, c.inlet_index, c.sink.num_inlets),
                c.sink.position[1],
            ))
        shifts: Dict[int, int] = {}
        for node in self.nodes:
            if isinstance(node, Subpatch):
                shifts.update(node.src._comment_shifts(font_size))
                continue
            if not isinstance(node, Comment):
                continue
            x, top = node.position
            lines = unescape(node.parameters["content"]).split("\n")
            n_lines = sum(max(1, math.ceil(len(line) / COMMENT_WRAP)) for line in lines)
            bottom = top + n_lines * line_h
            new_x = float(x)
            for _ in range(len(segs)):
                bands = [b for s in segs if (b := _x_in_band(s, top, bottom))]
                hits = [hi for lo, hi in bands
                        if hi > new_x - COMMENT_CLEARANCE and lo < new_x + char_w]
                if not hits:
                    break
                new_x = max(hits) + COMMENT_CLEARANCE
            if new_x != x:
                shifts[id(node)] = math.ceil(new_x)
        return shifts

    def save(
        self,
        filename: Optional[Union[str, Path]] = None,
        *,
        to_dir: Optional[Union[str, Path]] = None,
    ) -> None:
        """Save the patch to a file.

        Parameters
        ----------
        filename : str or Path, optional
            Path to the output .pd file. If not provided, uses the filename
            from the constructor.
        to_dir : str or Path, optional
            Directory to write into, created if missing. Only the base name of
            *filename* is used, so one patch can be written to several
            directories.

        Raises
        ------
        ValueError
            If no filename is provided and none was set in constructor.
        """
        fn = Path(filename) if filename is not None else self.filename
        if fn is None:
            raise ValueError("No filename specified. Provide filename or set in constructor.")
        if to_dir is not None:
            d = Path(to_dir)
            d.mkdir(parents=True, exist_ok=True)
            fn = d / fn.name
        with open(fn, "w", encoding="utf-8", newline="\n") as f:
            f.write(str(self) + "\n")

    def validate_connections(
        self, check_cycles: bool = True, *, raise_on_error: bool = True
    ) -> List[str]:
        """Validate all connections in the patch.

        Checks that:
        - Both endpoints are in the patch
        - Outlet indices are within bounds (if num_outlets is specified on source node)
        - Inlet indices are within bounds (if num_inlets is specified on sink node)
        - No signal outlet feeds a control-only inlet (where both port types are known)
        - Optionally detects cycles in the connection graph

        Parameters
        ----------
        check_cycles : bool
            If True, also check for cycles and issue warnings (default: True)
        raise_on_error : bool
            If True (default), raise ``InvalidConnectionError`` when any
            connection is invalid. If False, return the errors instead, which
            is the only way to receive a non-empty list.

        Returns
        -------
        list of str
            Validation error messages. Always empty when *raise_on_error* is
            True, since a non-empty result raises instead.

        Raises
        ------
        InvalidConnectionError
            If any connection references an invalid inlet or outlet index and
            *raise_on_error* is True. Connections to nodes whose
            num_inlets/num_outlets are unknown are not checked.

        Examples
        --------
        >>> patch = Patcher()
        >>> osc = patch.add('osc~ 440')
        >>> dac = patch.add('dac~')
        >>> patch.link(osc, dac)
        >>> patch.validate_connections()
        []

        Collect problems instead of raising:

        >>> errors = patch.validate_connections(raise_on_error=False)
        >>> if errors:
        ...     print("Validation errors:", errors)
        """
        errors: List[str] = []
        present = {id(n) for n in self.nodes}

        for conn in self.connections:
            source_node = conn.source
            sink_node = conn.sink
            missing = [n for n in (source_node, sink_node) if id(n) not in present]
            if missing:
                errors.extend(f"Connection endpoint {n!r} not found in patch" for n in missing)
                continue

            # Validate outlet index
            if source_node.num_outlets is not None:
                if conn.outlet_index >= source_node.num_outlets:
                    errors.append(
                        f"Invalid outlet index {conn.outlet_index} on {source_node!r} "
                        f"(has {source_node.num_outlets} outlets)"
                    )
                elif conn.outlet_index < 0:
                    errors.append(f"Negative outlet index {conn.outlet_index} on {source_node!r}")

            # Validate inlet index
            if sink_node.num_inlets is not None:
                if conn.inlet_index >= sink_node.num_inlets:
                    errors.append(
                        f"Invalid inlet index {conn.inlet_index} on {sink_node!r} "
                        f"(has {sink_node.num_inlets} inlets)"
                    )
                elif conn.inlet_index < 0:
                    errors.append(f"Negative inlet index {conn.inlet_index} on {sink_node!r}")

            mismatch = _signal_mismatch(source_node, conn.outlet_index, sink_node, conn.inlet_index)
            if mismatch is not None:
                errors.append(mismatch)

        # Check for cycles if requested
        if check_cycles:
            cycles = self.detect_cycles()
            if cycles:
                for cycle in cycles:
                    cycle_nodes = [repr(self.nodes[i]) for i in cycle]
                    warnings.warn(f"Cycle detected: {' -> '.join(cycle_nodes)}", CycleWarning)

        if errors and raise_on_error:
            raise InvalidConnectionError(
                f"Found {len(errors)} invalid connection(s):\n"
                + "\n".join(f"  - {e}" for e in errors)
            )

        return errors

    def detect_cycles(self) -> List[List[int]]:
        """Detect cycles in the connection graph.

        Uses depth-first search to find all cycles in the patch's
        connection graph. Note that PureData allows cycles (for feedback),
        so this is informational rather than an error.

        Returns
        -------
        list of list of int
            Each inner list contains node indices forming a cycle.
            Empty list if no cycles found.

        Examples
        --------
        >>> patch = Patcher()
        >>> a = patch.add('delread~ delay')
        >>> b = patch.add('+~')
        >>> c = patch.add('delwrite~ delay')
        >>> patch.link(a, b)
        >>> patch.link(b, c)
        >>> cycles = patch.detect_cycles()

        Notes
        -----
        The traversal is iterative. A recursive one overflows the interpreter
        stack on a patch a few thousand nodes deep, and ``validate_connections()``
        calls this by default.
        """
        # Build adjacency list over node-list positions
        adjacency: Dict[int, List[int]] = {i: [] for i in range(len(self.nodes))}
        for source, sink in self._position_edges():
            if sink not in adjacency[source]:
                adjacency[source].append(sink)

        cycles: List[List[int]] = []
        visited: Set[int] = set()
        on_path: Set[int] = set()
        path: List[int] = []

        for start in range(len(self.nodes)):
            if start in visited:
                continue
            # Each stack frame is (node, index of the next neighbour to visit).
            stack: List[Tuple[int, int]] = [(start, 0)]
            visited.add(start)
            on_path.add(start)
            path.append(start)

            while stack:
                node, next_index = stack[-1]
                neighbors = adjacency[node]
                if next_index < len(neighbors):
                    stack[-1] = (node, next_index + 1)
                    neighbor = neighbors[next_index]
                    if neighbor in on_path:
                        # Back edge: the cycle is the path from that node on.
                        cycle_start = path.index(neighbor)
                        cycles.append(path[cycle_start:] + [neighbor])
                    elif neighbor not in visited:
                        visited.add(neighbor)
                        on_path.add(neighbor)
                        path.append(neighbor)
                        stack.append((neighbor, 0))
                else:
                    stack.pop()
                    on_path.discard(node)
                    path.pop()

        return cycles

    def _position_edges(self) -> List[Tuple[int, int]]:
        """Each connection as a (source, sink) pair of positions in ``self.nodes``.

        A connection whose endpoint has left the patch is skipped.
        """
        positions = {id(n): i for i, n in enumerate(self.nodes)}
        return [
            (positions[id(c.source)], positions[id(c.sink)])
            for c in self.connections
            if id(c.source) in positions and id(c.sink) in positions
        ]

    def get_connection_stats(self) -> Dict[str, Any]:
        """Get statistics about connections in the patch.

        Returns
        -------
        dict
            Statistics including:
            - total_connections: Total number of connections
            - nodes_with_connections: Number of nodes that have connections
            - max_inlets_used: Maximum inlet index used
            - max_outlets_used: Maximum outlet index used
            - validation_coverage: Percentage of nodes with inlet/outlet counts specified
        """
        if not self.connections:
            return {
                "total_connections": 0,
                "nodes_with_connections": 0,
                "max_inlets_used": 0,
                "max_outlets_used": 0,
                "validation_coverage": 0.0,
            }

        connected_nodes = set()
        max_inlet = 0
        max_outlet = 0

        for conn in self.connections:
            connected_nodes.add(id(conn.source))
            connected_nodes.add(id(conn.sink))
            max_inlet = max(max_inlet, conn.inlet_index)
            max_outlet = max(max_outlet, conn.outlet_index)

        nodes_with_counts = sum(
            1 for n in self.nodes if n.num_inlets is not None or n.num_outlets is not None
        )
        coverage = nodes_with_counts / len(self.nodes) * 100 if self.nodes else 0

        return {
            "total_connections": len(self.connections),
            "nodes_with_connections": len(connected_nodes),
            "max_inlets_used": max_inlet,
            "max_outlets_used": max_outlet,
            "validation_coverage": round(coverage, 1),
        }

    def to_svg(
        self,
        padding: int = 20,
        node_height: int = 20,
        min_node_width: int = 60,
        char_width: int = 7,
        font_size: int = 11,
        show_labels: bool = True,
    ) -> str:
        """Export the patch as an SVG diagram.

        Generates an SVG visualization of the patch showing all nodes
        as boxes and connections as lines between them.

        Parameters
        ----------
        padding : int
            Padding around the diagram (default: 20)
        node_height : int
            Height of each node box (default: 20)
        min_node_width : int
            Minimum width of a node box (default: 60)
        char_width : int
            Estimated width per character for sizing (default: 7)
        font_size : int
            Font size for node labels (default: 11)
        show_labels : bool
            Whether to show text labels in nodes (default: True)

        Returns
        -------
        str
            SVG markup as a string

        Example
        -------
        >>> p = Patcher()
        >>> osc = p.add('osc~ 440')
        >>> dac = p.add('dac~')
        >>> p.link(osc, dac)
        >>> svg = p.to_svg()
        >>> with open('patch.svg', 'w') as f:
        ...     f.write(svg)
        """
        if not self.nodes:
            return '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"></svg>'

        def get_node_text(node: Node) -> str:
            """Extract display text from a node.

            Ordered most specific first: a bare ``"text" in params`` check would
            also catch Msg, and ``"name" in params`` would also catch Array,
            leaving their own labels unreachable.
            """
            params = node.parameters
            if isinstance(node, Msg):
                return f"msg: {params.get('text', '')}"
            if isinstance(node, Array):
                return f"array: {params.get('name', '')}"
            if isinstance(node, Float):
                return "floatatom"
            if isinstance(node, Comment):
                return str(params.get("content", ""))
            if "text" in params:
                return str(params["text"])
            if "name" in params:
                return f"[{params['name']}]"
            return str(type(node).__name__)

        def get_node_width(text: str) -> int:
            """Calculate node width based on text length."""
            return max(min_node_width, len(text) * char_width + 16)

        # Calculate node dimensions and bounds
        node_info: Dict[int, Dict[str, Any]] = {}
        min_x, min_y = float("inf"), float("inf")
        max_x, max_y = 0.0, 0.0

        for node in self.nodes:
            if node.hidden:
                continue

            x, y = node.position
            text = get_node_text(node)
            width = get_node_width(text)

            node_info[id(node)] = {
                "x": x,
                "y": y,
                "width": width,
                "height": node_height,
                "text": text,
                "type": type(node).__name__,
            }

            min_x = min(min_x, x)
            min_y = min(min_y, y)
            max_x = max(max_x, x + width)
            max_y = max(max_y, y + node_height)

        # Handle empty/all-hidden case
        if min_x == float("inf"):
            return '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"></svg>'

        # SVG dimensions
        svg_width = int(max_x - min_x + 2 * padding)
        svg_height = int(max_y - min_y + 2 * padding)

        # Offset to normalize coordinates
        offset_x = int(-min_x + padding)
        offset_y = int(-min_y + padding)

        # Build SVG
        lines = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{svg_width}" height="{svg_height}">',
            "  <defs>",
            "    <style>",
            "      .node { fill: #f5f5f5; stroke: #333; stroke-width: 1; }",
            "      .node-msg { fill: #fff8e1; }",
            "      .node-subpatch { fill: #e3f2fd; }",
            "      .node-gui { fill: #f3e5f5; }",
            "      .node-text { font-family: monospace; font-size: "
            + str(font_size)
            + "px; fill: #333; }",
            "      .connection { stroke: #666; stroke-width: 1.5; fill: none; }",
            "    </style>",
            "  </defs>",
            "",
        ]

        # Draw connections first (behind nodes)
        lines.append("  <!-- Connections -->")
        for conn in self.connections:
            source_info = node_info.get(id(conn.source))
            sink_info = node_info.get(id(conn.sink))

            if source_info is None or sink_info is None:
                continue

            # Calculate connection points
            # Outlets are at the bottom of source, inlets at the top of sink
            src_x = int(source_info["x"]) + offset_x + int(source_info["width"]) // 2
            src_y = int(source_info["y"]) + offset_y + int(source_info["height"])

            sink_x = int(sink_info["x"]) + offset_x + int(sink_info["width"]) // 2
            sink_y = int(sink_info["y"]) + offset_y

            # Use a curved path for better visualization
            mid_y = (src_y + sink_y) // 2
            lines.append(
                f'  <path class="connection" d="M {src_x} {src_y} '
                f'C {src_x} {mid_y}, {sink_x} {mid_y}, {sink_x} {sink_y}"/>'
            )

        # Draw nodes
        lines.append("")
        lines.append("  <!-- Nodes -->")
        for info in node_info.values():
            x = int(info["x"]) + offset_x
            y = int(info["y"]) + offset_y
            w = int(info["width"])
            h = int(info["height"])

            # Determine node class based on type
            node_class = "node"
            if info["type"] == "Msg":
                node_class = "node node-msg"
            elif info["type"] == "Subpatch":
                node_class = "node node-subpatch"
            elif info["type"] in (
                "Bang",
                "Toggle",
                "VSlider",
                "HSlider",
                "VRadio",
                "HRadio",
                "NumberBox",
                "Canvas",
                "VU",
            ):
                node_class = "node node-gui"

            lines.append(
                f'  <rect class="{node_class}" x="{x}" y="{y}" width="{w}" height="{h}" rx="2"/>'
            )

            if show_labels:
                # Truncate text if too long
                text = str(info["text"])
                max_chars = max(0, (w - 8) // char_width)
                if len(text) > max_chars:
                    text = text[: max(0, max_chars - 2)] + ".."

                text_x = x + 4
                text_y = y + h - 5
                # Escape XML entities
                text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                lines.append(f'  <text class="node-text" x="{text_x}" y="{text_y}">{text}</text>')

        lines.append("</svg>")
        return "\n".join(lines)

    def save_svg(self, filename: str, **kwargs: Any) -> None:
        """Save the patch visualization as an SVG file.

        Parameters
        ----------
        filename : str
            Path to the output .svg file
        **kwargs
            Additional arguments passed to to_svg()

        Example
        -------
        >>> p = Patcher()
        >>> osc = p.add('osc~ 440')
        >>> dac = p.add('dac~')
        >>> p.link(osc, dac)
        >>> p.save_svg('patch.svg')
        """
        with open(filename, "w", encoding="utf-8") as f:
            f.write(self.to_svg(**kwargs))

    def _remove_nodes(self, ids: Set[int]) -> None:
        """Drop the nodes whose ``id()`` is in *ids*, and every connection touching one.

        The layout is reset if its row anchors were removed.
        """
        if not ids:
            return
        self.nodes = [n for n in self.nodes if id(n) not in ids]
        self.connections = [
            c for c in self.connections if id(c.source) not in ids and id(c.sink) not in ids
        ]
        self._explicit_x -= ids
        anchors = (self.layout.row_head, self.layout.row_tail)
        if any(a is not None and id(a) in ids for a in anchors):
            self.layout.reset()

    def optimize(
        self,
        *,
        recursive: bool = False,
        collapsible_objects: FrozenSet[str] = frozenset(),
    ) -> Dict[str, int]:
        """Remove unused elements and simplify connections.

        Runs three passes in order:

        1. **Deduplicate connections** -- drop exact-duplicate patch cords.
        2. **Pass-through collapse** -- for each ``Obj`` node whose class name
           is in *collapsible_objects*, that has exactly 1 inlet, 1 outlet,
           no creation arguments, and exactly 1 incoming + 1 outgoing
           connection: replace the two connections with a single direct one and
           remove the intermediate node. The caller must ensure that collapsing
           the intermediate node does not change message semantics.
        3. **Unused element removal** -- remove ``Obj`` nodes that have no
           connections and are not protected types (GUI, Comment, Subpatch,
           Abstraction, Array, Msg, Float), are not structural objects that do
           their job without patch cords (``inlet``, ``outlet``, ``table``,
           ``declare``, ``block~``, ... -- see ``_STRUCTURAL_OBJECTS``), and do
           not have active send/receive parameters.

        Parameters
        ----------
        recursive : bool
            If True, call ``optimize()`` on the inner patch of every
            ``Subpatch`` node first (default: False).
        collapsible_objects : frozenset of str
            Set of Pd class names eligible for pass-through collapse
            (default: empty -- no collapse unless opt-in).

        Returns
        -------
        dict with str keys and int values
            ``nodes_removed``, ``connections_removed``, ``duplicates_removed``,
            ``pass_throughs_collapsed``, ``subpatches_optimized``.
        """
        stats: Dict[str, int] = {
            "nodes_removed": 0,
            "connections_removed": 0,
            "duplicates_removed": 0,
            "pass_throughs_collapsed": 0,
            "subpatches_optimized": 0,
        }

        # --- Recursive pass ---
        if recursive:
            for node in self.nodes:
                if isinstance(node, Subpatch):
                    node.src.optimize(
                        recursive=True,
                        collapsible_objects=collapsible_objects,
                    )
                    stats["subpatches_optimized"] += 1

        initial_connection_count = len(self.connections)

        # --- Pass 1: Deduplicate connections ---
        seen: Set[Connection] = set()
        deduped: List[Connection] = []
        for conn in self.connections:
            if conn not in seen:
                seen.add(conn)
                deduped.append(conn)
        stats["duplicates_removed"] = len(self.connections) - len(deduped)
        self.connections = deduped

        # --- Pass 2: Pass-through collapse ---
        removal_set: Set[int] = set()  # id() of nodes to remove
        if collapsible_objects:
            # Build inverse indices for O(1) lookup
            conn_by_sink: Dict[Node, List[Connection]] = {}
            conn_by_source: Dict[Node, List[Connection]] = {}
            for c in self.connections:
                conn_by_sink.setdefault(c.sink, []).append(c)
                conn_by_source.setdefault(c.source, []).append(c)

            conns_to_remove: Set[int] = set()  # id() of connections to remove
            # Bypass edges keyed by the node they replace, resolved transitively
            # afterwards.  Emitting them directly would break when two
            # collapsible nodes are adjacent: the bypass for the first would
            # point at the second, which is itself about to be removed, and the
            # whole chain would be dropped instead of joined.
            bypass: Dict[Node, Tuple[Connection, Connection]] = {}

            for node in self.nodes:
                if not isinstance(node, Obj):
                    continue
                text_parts = node.parameters["text"].split()
                class_name = text_parts[0] if text_parts else ""
                if class_name not in collapsible_objects:
                    continue
                # Must have no creation args
                if len(text_parts) > 1:
                    continue
                # Must have exactly 1 inlet and 1 outlet
                if node.num_inlets != 1 or node.num_outlets != 1:
                    continue
                # Find incoming and outgoing connections
                incoming = conn_by_sink.get(node, [])
                outgoing = conn_by_source.get(node, [])
                if len(incoming) != 1 or len(outgoing) != 1:
                    continue
                inc = incoming[0]
                out = outgoing[0]
                bypass[node] = (inc, out)
                conns_to_remove.add(id(inc))
                conns_to_remove.add(id(out))
                removal_set.add(id(node))
                stats["pass_throughs_collapsed"] += 1

            conns_to_add = _resolve_bypasses(bypass)

            self.connections = [
                c for c in self.connections if id(c) not in conns_to_remove
            ] + conns_to_add

        # --- Pass 3: Unused element removal ---
        connected_nodes: Set[int] = set()
        for conn in self.connections:
            connected_nodes.add(id(conn.source))
            connected_nodes.add(id(conn.sink))

        for node in self.nodes:
            if id(node) in connected_nodes or id(node) in removal_set:
                continue
            if isinstance(node, _PROTECTED_TYPES):
                continue
            if node.pd_class_name in _STRUCTURAL_OBJECTS:
                continue
            if _has_active_send_receive(node):
                continue
            removal_set.add(id(node))

        stats["nodes_removed"] = len(removal_set)

        self._remove_nodes(removal_set)

        stats["connections_removed"] = initial_connection_count - len(self.connections)

        return stats

    def auto_layout(
        self,
        margin: int = 50,
        row_spacing: int = 40,
        col_spacing: int = 120,
        align_columns: bool = True,
    ) -> None:
        """Automatically layout nodes based on signal flow.

        Performs a topological sort of the connection graph and positions
        nodes in rows based on their depth in the graph. Source nodes
        (no inputs) are placed at the top, sink nodes (no outputs) at
        the bottom.

        Parameters
        ----------
        margin : int
            Margin from canvas edge (default: 50)
        row_spacing : int
            Vertical spacing between rows (default: 40)
        col_spacing : int
            Horizontal spacing between nodes in same row (default: 120)
        align_columns : bool
            If True, try to align connected nodes vertically (default: True)

        Example
        -------
        >>> p = Patcher()
        >>> osc = p.add('osc~ 440')
        >>> gain = p.add('*~ 0.5')
        >>> dac = p.add('dac~')
        >>> p.link(osc, gain)
        >>> p.link(gain, dac)
        >>> p.auto_layout()  # Arranges: osc -> gain -> dac vertically
        """
        if not self.nodes:
            return

        # Build adjacency lists
        n = len(self.nodes)
        outgoing: Dict[int, Set[int]] = {i: set() for i in range(n)}
        incoming: Dict[int, Set[int]] = {i: set() for i in range(n)}

        for source, sink in self._position_edges():
            outgoing[source].add(sink)
            incoming[sink].add(source)

        # Detect back-edges via iterative DFS to break cycles
        back_edges: Set[Tuple[int, int]] = set()
        visited: Set[int] = set()
        on_stack: Set[int] = set()
        for start in range(n):
            if start in visited or self.nodes[start].hidden:
                continue
            stack: List[Tuple[int, int]] = [(start, 0)]
            on_stack.add(start)
            while stack:
                node_id, idx = stack[-1]
                neighbors = sorted(outgoing[node_id])
                if idx < len(neighbors):
                    stack[-1] = (node_id, idx + 1)
                    neighbor = neighbors[idx]
                    if neighbor in on_stack:
                        back_edges.add((node_id, neighbor))
                    elif neighbor not in visited and not self.nodes[neighbor].hidden:
                        on_stack.add(neighbor)
                        stack.append((neighbor, 0))
                else:
                    on_stack.discard(node_id)
                    visited.add(node_id)
                    stack.pop()

        # Build DAG by excluding back-edges
        dag_outgoing: Dict[int, Set[int]] = {i: set() for i in range(n)}
        dag_incoming: Dict[int, Set[int]] = {i: set() for i in range(n)}
        for i in range(n):
            for j in outgoing[i]:
                if (i, j) not in back_edges:
                    dag_outgoing[i].add(j)
                    dag_incoming[j].add(i)

        # Calculate depth for each node using BFS from sources on the DAG
        # Depth = longest path from any source to this node
        depth: Dict[int, int] = {}

        # Find source nodes (no incoming connections in DAG)
        sources = [i for i in range(n) if not dag_incoming[i] and not self.nodes[i].hidden]

        # If no clear sources, use all non-hidden nodes as potential starts
        if not sources:
            sources = [i for i in range(n) if not self.nodes[i].hidden]

        # BFS to assign depths (on DAG, guaranteed to terminate)
        queue: deque[int] = deque()

        for src in sources:
            if src not in depth:
                depth[src] = 0
                queue.append(src)

        while queue:
            current = queue.popleft()
            for neighbor in dag_outgoing[current]:
                new_depth = depth[current] + 1
                if neighbor not in depth or depth[neighbor] < new_depth:
                    depth[neighbor] = new_depth
                    queue.append(neighbor)

        # Assign depth 0 to any remaining unvisited nodes
        for i in range(n):
            if i not in depth and not self.nodes[i].hidden:
                depth[i] = 0

        # Group nodes by depth
        rows: Dict[int, List[int]] = {}
        for node_idx, d in depth.items():
            if d not in rows:
                rows[d] = []
            rows[d].append(node_idx)

        # Sort rows by depth and nodes within rows for consistency
        sorted_depths = sorted(rows.keys())

        # If align_columns is True, try to position nodes below their parents
        if align_columns and len(sorted_depths) > 1:
            # For each row after the first, order nodes based on parent positions
            for depth_idx in range(1, len(sorted_depths)):
                d = sorted_depths[depth_idx]
                prev_d = sorted_depths[depth_idx - 1]

                # Get x positions of nodes in previous row
                prev_positions = {}
                for i, node_idx in enumerate(rows[prev_d]):
                    prev_positions[node_idx] = i

                # Sort current row nodes by average parent position
                def parent_position(node_idx: int) -> float:
                    parents = [p for p in incoming[node_idx] if p in prev_positions]
                    if parents:
                        return sum(prev_positions[p] for p in parents) / len(parents)
                    return float("inf")

                rows[d].sort(key=parent_position)

        # Assign positions
        for d in sorted_depths:
            row_nodes = rows[d]
            y = margin + d * row_spacing

            start_x = margin

            for i, node_idx in enumerate(row_nodes):
                node = self.nodes[node_idx]
                x = start_x + i * col_spacing

                # Update node position
                node.parameters["x_pos"] = x
                node.parameters["y_pos"] = y
