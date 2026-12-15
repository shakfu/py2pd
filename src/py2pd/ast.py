"""
Abstract Syntax Tree representation for PureData patches.

This module provides:
- Immutable AST node classes representing PureData elements
- A parser to read .pd files into AST
- A serializer to write AST back to .pd format
- Round-trip conversion support

Example usage:
    >>> from py2pd.ast import parse_file, serialize
    >>> ast = parse_file('patch.pd')
    >>> print(ast)
    >>> with open('output.pd', 'w') as f:
    ...     f.write(serialize(ast))
"""

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable, List, Optional, Tuple, Union
import warnings

if TYPE_CHECKING:
    from . import api


# An IEM GUI colour is either a legacy packed negative integer (Pd < 0.47)
# or a hex string such as ``#fcfcfc`` (Pd >= 0.47).  Both forms are preserved
# verbatim so that a parsed patch serialises back to the form it was read in.
IemColor = Union[int, str]


def _fmt_num(value: float) -> str:
    """Format a number the way Pd writes it -- integral values without a decimal point."""
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, int):
        return str(value)
    if value == int(value) and abs(value) < 1e16:
        return str(int(value))
    return repr(value)


# AST Node Types


@dataclass(frozen=True)
class Position:
    """2D position in the patch canvas."""

    x: int
    y: int

    def __str__(self) -> str:
        return f"{self.x} {self.y}"


@dataclass(frozen=True)
class CanvasProperties:
    """Properties of a PureData canvas (main patch or subpatch)."""

    x: int = 0
    y: int = 50
    width: int = 1000
    height: int = 600
    font_size: int = 10
    name: Optional[str] = None  # For subpatches
    open_on_load: int = 0  # 0 = closed, 1 = open

    def __str__(self) -> str:
        if self.name:
            return f"{self.x} {self.y} {self.width} {self.height} {self.name} {self.open_on_load}"
        return f"{self.x} {self.y} {self.width} {self.height} {self.font_size}"


@dataclass(frozen=True)
class PdObj:
    """A PureData object (#X obj)."""

    position: Position
    class_name: str
    args: Tuple[str, ...] = field(default_factory=tuple)

    @property
    def pd_class_name(self) -> Optional[str]:
        """The PureData class name a validator should check this element against."""
        return self.class_name

    @property
    def text(self) -> str:
        """Full object text as it appears in the patch (class name + args)."""
        if self.args:
            return f"{self.class_name} {' '.join(self.args)}"
        return self.class_name

    def __str__(self) -> str:
        return f"#X obj {self.position} {self.text};"


@dataclass(frozen=True)
class PdMsg:
    """A PureData message box (#X msg)."""

    position: Position
    content: str

    def __str__(self) -> str:
        return f"#X msg {self.position} {self.content};"


@dataclass(frozen=True)
class PdFloatAtom:
    """A PureData number box (#X floatatom)."""

    position: Position
    width: int = 5
    lower_limit: float = 0
    upper_limit: float = 0
    label_pos: int = 0  # 0=left, 1=right, 2=top, 3=bottom
    label: str = "-"
    receive: str = "-"
    send: str = "-"
    font_size: Optional[int] = None

    @property
    def pd_class_name(self) -> Optional[str]:
        return "floatatom"

    def __str__(self) -> str:
        tail = "" if self.font_size is None else f" {self.font_size}"
        return (
            f"#X floatatom {self.position} {self.width} "
            f"{_fmt_num(self.lower_limit)} {_fmt_num(self.upper_limit)} {self.label_pos} "
            f"{self.label} {self.receive} {self.send}{tail};"
        )


@dataclass(frozen=True)
class PdSymbolAtom:
    """A PureData symbol box (#X symbolatom)."""

    position: Position
    width: int = 10
    lower_limit: float = 0
    upper_limit: float = 0
    label_pos: int = 0
    label: str = "-"
    receive: str = "-"
    send: str = "-"
    font_size: Optional[int] = None

    @property
    def pd_class_name(self) -> Optional[str]:
        return "symbolatom"

    def __str__(self) -> str:
        tail = "" if self.font_size is None else f" {self.font_size}"
        return (
            f"#X symbolatom {self.position} {self.width} "
            f"{_fmt_num(self.lower_limit)} {_fmt_num(self.upper_limit)} {self.label_pos} "
            f"{self.label} {self.receive} {self.send}{tail};"
        )


@dataclass(frozen=True)
class PdText:
    """A PureData comment (#X text)."""

    position: Position
    content: str

    def __str__(self) -> str:
        return f"#X text {self.position} {self.content};"


@dataclass(frozen=True)
class PdArray:
    """A PureData array declaration (#X array)."""

    name: str
    size: int
    dtype: str = "float"
    save_flag: int = 0

    def __str__(self) -> str:
        return f"#X array {self.name} {self.size} {self.dtype} {self.save_flag};"


@dataclass(frozen=True)
class PdConnect:
    """A connection between two objects (#X connect)."""

    source_id: int
    outlet_id: int
    sink_id: int
    inlet_id: int

    def __str__(self) -> str:
        return f"#X connect {self.source_id} {self.outlet_id} {self.sink_id} {self.inlet_id};"


@dataclass(frozen=True)
class PdCoords:
    """Graph-on-parent coordinates (``#X coords``).

    Pd writes this statement with either seven or nine values::

        #X coords <x_from> <y_from> <x_to> <y_to> <width> <height> <gop>;
        #X coords <x_from> <y_from> <x_to> <y_to> <width> <height> <gop> <xm> <ym>;

    There is no separate "hide name" field: hiding the object name and arguments
    is encoded as ``graph_on_parent == 2``.  Use the :attr:`hide_name` property
    rather than reading the flag directly.

    Attributes
    ----------
    graph_on_parent : int
        0 = not a graph-on-parent canvas, 1 = graph-on-parent,
        2 = graph-on-parent with the object name and arguments hidden.
    x_margin, y_margin : int or None
        Viewport margins.  ``None`` means the source used the seven-value form;
        the serializer then writes seven values back.
    """

    x_from: float = 0
    y_from: float = 1
    x_to: float = 1
    y_to: float = 0
    width: int = 85
    height: int = 60
    graph_on_parent: int = 1
    x_margin: Optional[int] = None
    y_margin: Optional[int] = None

    @property
    def hide_name(self) -> bool:
        """True if the object name and arguments are hidden (``graph_on_parent == 2``)."""
        return self.graph_on_parent >= 2

    def __str__(self) -> str:
        base = (
            f"#X coords {_fmt_num(self.x_from)} {_fmt_num(self.y_from)} "
            f"{_fmt_num(self.x_to)} {_fmt_num(self.y_to)} "
            f"{self.width} {self.height} {self.graph_on_parent}"
        )
        if self.x_margin is None and self.y_margin is None:
            return base + ";"
        return f"{base} {self.x_margin or 0} {self.y_margin or 0};"


@dataclass(frozen=True)
class PdRaw:
    """A statement py2pd has no dedicated node for, preserved verbatim.

    Used for directives outside the modelled subset -- ``#N struct``,
    ``#X scalar``, ``#X listbox``, ``#A`` array data, ``#X f`` box widths and
    anything else unrecognised.  The original text is stored unchanged so that
    parsing and re-serializing a patch does not discard or rewrite it.

    Attributes
    ----------
    text : str
        The statement exactly as it appeared, without its trailing semicolon.
    is_object : bool
        Whether Pd counts this statement as an object on the canvas.  This
        matters because ``#X connect`` indices refer to object position:
        ``#X scalar`` and ``#X listbox`` occupy an index, ``#A`` and
        ``#X f`` do not.
    """

    text: str
    is_object: bool = False

    def __str__(self) -> str:
        return f"{self.text};"


@dataclass(frozen=True)
class PdDeclare:
    """A declare statement (#X declare) for search paths and libraries."""

    paths: Tuple[str, ...] = field(default_factory=tuple)
    libs: Tuple[str, ...] = field(default_factory=tuple)
    stdpath: bool = False
    stdlib: bool = False
    args: Optional[Tuple[str, ...]] = None

    def __str__(self) -> str:
        if self.args is not None:
            return " ".join(("#X", "declare") + self.args) + ";"
        parts = ["#X declare"]
        for p in self.paths:
            parts.append(f"-path {p}")
        for lib in self.libs:
            parts.append(f"-lib {lib}")
        if self.stdpath:
            parts.append("-stdpath")
        if self.stdlib:
            parts.append("-stdlib")
        return " ".join(parts) + ";"


@dataclass(frozen=True)
class PdRestore:
    """Subpatch restore command (``#X restore``).

    Pd closes a nested canvas with either ``#X restore <x> <y> pd <name>;`` for a
    subpatch or ``#X restore <x> <y> graph;`` for an array/graph canvas. Older
    files use a bare ``#X pop;``. *kind* records which form was used so all
    three serialize back unchanged.
    """

    position: Position
    name: str = ""
    kind: str = "pd"

    @property
    def is_graph(self) -> bool:
        """True if this closes an array/graph canvas rather than a subpatch."""
        return self.kind == "graph"

    def __str__(self) -> str:
        if self.kind == "pop":
            return "#X pop;"
        if not self.name:
            return f"#X restore {self.position} {self.kind};"
        return f"#X restore {self.position} {self.kind} {self.name};"


# GUI objects
@dataclass(frozen=True)
class PdBng:
    """Bang button (#X obj ... bng)."""

    position: Position
    size: int = 15
    hold: int = 250
    interrupt: int = 50
    init: int = 0
    send: str = "empty"
    receive: str = "empty"
    label: str = "empty"
    label_x: int = 17
    label_y: int = 7
    font: int = 0
    font_size: int = 10
    bg_color: IemColor = -262144
    fg_color: IemColor = -1
    label_color: IemColor = -1

    @property
    def pd_class_name(self) -> Optional[str]:
        return "bng"

    def __str__(self) -> str:
        return (
            f"#X obj {self.position} bng {self.size} {self.hold} {self.interrupt} "
            f"{self.init} {self.send} {self.receive} {self.label} "
            f"{self.label_x} {self.label_y} {self.font} {self.font_size} "
            f"{self.bg_color} {self.fg_color} {self.label_color};"
        )


@dataclass(frozen=True)
class PdTgl:
    """Toggle button (#X obj ... tgl)."""

    position: Position
    size: int = 15
    init: int = 0
    send: str = "empty"
    receive: str = "empty"
    label: str = "empty"
    label_x: int = 17
    label_y: int = 7
    font: int = 0
    font_size: int = 10
    bg_color: IemColor = -262144
    fg_color: IemColor = -1
    label_color: IemColor = -1
    init_value: int = 0
    default_value: int = 0

    @property
    def pd_class_name(self) -> Optional[str]:
        return "tgl"

    def __str__(self) -> str:
        return (
            f"#X obj {self.position} tgl {self.size} {self.init} "
            f"{self.send} {self.receive} {self.label} "
            f"{self.label_x} {self.label_y} {self.font} {self.font_size} "
            f"{self.bg_color} {self.fg_color} {self.label_color} "
            f"{self.init_value} {self.default_value};"
        )


@dataclass(frozen=True)
class PdNbx:
    """IEM number box (#X obj ... nbx)."""

    position: Position
    width: int = 5
    height: int = 14
    min_val: float = -1e37
    max_val: float = 1e37
    log_flag: int = 0
    init: int = 0
    send: str = "empty"
    receive: str = "empty"
    label: str = "empty"
    label_x: int = 0
    label_y: int = -8
    font: int = 0
    font_size: int = 10
    bg_color: IemColor = -262144
    fg_color: IemColor = -1
    label_color: IemColor = -1
    init_value: float = 0.0
    log_height: int = 256

    @property
    def pd_class_name(self) -> Optional[str]:
        return "nbx"

    def __str__(self) -> str:
        return (
            f"#X obj {self.position} nbx {self.width} {self.height} "
            f"{_fmt_num(self.min_val)} {_fmt_num(self.max_val)} {self.log_flag} {self.init} "
            f"{self.send} {self.receive} {self.label} "
            f"{self.label_x} {self.label_y} {self.font} {self.font_size} "
            f"{self.bg_color} {self.fg_color} {self.label_color} "
            f"{_fmt_num(self.init_value)} {self.log_height};"
        )


@dataclass(frozen=True)
class PdVsl:
    """Vertical slider (#X obj ... vsl)."""

    position: Position
    width: int = 15
    height: int = 128
    min_val: float = 0.0
    max_val: float = 127.0
    log_flag: int = 0
    init: int = 0
    send: str = "empty"
    receive: str = "empty"
    label: str = "empty"
    label_x: int = 0
    label_y: int = -9
    font: int = 0
    font_size: int = 10
    bg_color: IemColor = -262144
    fg_color: IemColor = -1
    label_color: IemColor = -1
    init_value: float = 0.0
    steady: int = 1

    @property
    def pd_class_name(self) -> Optional[str]:
        return "vsl"

    def __str__(self) -> str:
        return (
            f"#X obj {self.position} vsl {self.width} {self.height} "
            f"{_fmt_num(self.min_val)} {_fmt_num(self.max_val)} {self.log_flag} {self.init} "
            f"{self.send} {self.receive} {self.label} "
            f"{self.label_x} {self.label_y} {self.font} {self.font_size} "
            f"{self.bg_color} {self.fg_color} {self.label_color} "
            f"{_fmt_num(self.init_value)} {self.steady};"
        )


@dataclass(frozen=True)
class PdHsl:
    """Horizontal slider (#X obj ... hsl)."""

    position: Position
    width: int = 128
    height: int = 15
    min_val: float = 0.0
    max_val: float = 127.0
    log_flag: int = 0
    init: int = 0
    send: str = "empty"
    receive: str = "empty"
    label: str = "empty"
    label_x: int = -2
    label_y: int = -8
    font: int = 0
    font_size: int = 10
    bg_color: IemColor = -262144
    fg_color: IemColor = -1
    label_color: IemColor = -1
    init_value: float = 0.0
    steady: int = 1

    @property
    def pd_class_name(self) -> Optional[str]:
        return "hsl"

    def __str__(self) -> str:
        return (
            f"#X obj {self.position} hsl {self.width} {self.height} "
            f"{_fmt_num(self.min_val)} {_fmt_num(self.max_val)} {self.log_flag} {self.init} "
            f"{self.send} {self.receive} {self.label} "
            f"{self.label_x} {self.label_y} {self.font} {self.font_size} "
            f"{self.bg_color} {self.fg_color} {self.label_color} "
            f"{_fmt_num(self.init_value)} {self.steady};"
        )


@dataclass(frozen=True)
class PdVradio:
    """Vertical radio buttons (#X obj ... vradio)."""

    position: Position
    size: int = 15
    new_old: int = 0
    init: int = 0
    number: int = 8
    send: str = "empty"
    receive: str = "empty"
    label: str = "empty"
    label_x: int = 0
    label_y: int = -8
    font: int = 0
    font_size: int = 10
    bg_color: IemColor = -262144
    fg_color: IemColor = -1
    label_color: IemColor = -1
    init_value: int = 0

    @property
    def pd_class_name(self) -> Optional[str]:
        return "vradio"

    def __str__(self) -> str:
        return (
            f"#X obj {self.position} vradio {self.size} {self.new_old} "
            f"{self.init} {self.number} {self.send} {self.receive} {self.label} "
            f"{self.label_x} {self.label_y} {self.font} {self.font_size} "
            f"{self.bg_color} {self.fg_color} {self.label_color} {self.init_value};"
        )


@dataclass(frozen=True)
class PdHradio:
    """Horizontal radio buttons (#X obj ... hradio)."""

    position: Position
    size: int = 15
    new_old: int = 0
    init: int = 0
    number: int = 8
    send: str = "empty"
    receive: str = "empty"
    label: str = "empty"
    label_x: int = 0
    label_y: int = -8
    font: int = 0
    font_size: int = 10
    bg_color: IemColor = -262144
    fg_color: IemColor = -1
    label_color: IemColor = -1
    init_value: int = 0

    @property
    def pd_class_name(self) -> Optional[str]:
        return "hradio"

    def __str__(self) -> str:
        return (
            f"#X obj {self.position} hradio {self.size} {self.new_old} "
            f"{self.init} {self.number} {self.send} {self.receive} {self.label} "
            f"{self.label_x} {self.label_y} {self.font} {self.font_size} "
            f"{self.bg_color} {self.fg_color} {self.label_color} {self.init_value};"
        )


@dataclass(frozen=True)
class PdCnv:
    """IEM canvas (#X obj ... cnv)."""

    position: Position
    size: int = 15
    width: int = 100
    height: int = 60
    send: str = "empty"
    receive: str = "empty"
    label: str = "empty"
    label_x: int = 20
    label_y: int = 12
    font: int = 0
    font_size: int = 14
    bg_color: IemColor = -233017
    label_color: IemColor = -1

    @property
    def pd_class_name(self) -> Optional[str]:
        return "cnv"

    def __str__(self) -> str:
        return (
            f"#X obj {self.position} cnv {self.size} {self.width} "
            f"{self.height} {self.send} {self.receive} {self.label} "
            f"{self.label_x} {self.label_y} {self.font} {self.font_size} "
            f"{self.bg_color} {self.label_color} 0;"
        )


@dataclass(frozen=True)
class PdVu:
    """VU meter (#X obj ... vu)."""

    position: Position
    width: int = 15
    height: int = 120
    receive: str = "empty"
    label: str = "empty"
    label_x: int = -1
    label_y: int = -8
    font: int = 0
    font_size: int = 10
    bg_color: IemColor = -262144
    label_color: IemColor = -1
    scale: int = 1

    @property
    def pd_class_name(self) -> Optional[str]:
        return "vu"

    def __str__(self) -> str:
        return (
            f"#X obj {self.position} vu {self.width} {self.height} "
            f"{self.receive} {self.label} "
            f"{self.label_x} {self.label_y} {self.font} {self.font_size} "
            f"{self.bg_color} {self.label_color} {self.scale} 0;"
        )


# Callback signatures used by the AST utility functions.
ElementTransformer = Callable[["PdElement"], Optional["PdElement"]]
"""Maps an element to a replacement, or to None to drop it."""

ElementPredicate = Callable[["PdElement"], bool]
"""Answers whether an element is one the caller is looking for."""


# Union type for all elements that can appear in a patch
PdElement = Union[
    PdObj,
    PdMsg,
    PdFloatAtom,
    PdSymbolAtom,
    PdText,
    PdArray,
    PdConnect,
    PdCoords,
    PdDeclare,
    PdRaw,
    PdBng,
    PdTgl,
    PdNbx,
    PdVsl,
    PdHsl,
    PdVradio,
    PdHradio,
    PdCnv,
    PdVu,
    "PdSubpatch",
]


@dataclass
class PdSubpatch:
    """A subpatch containing its own canvas and elements."""

    canvas: CanvasProperties
    elements: List[PdElement] = field(default_factory=list)
    restore: Optional[PdRestore] = None

    @property
    def pd_class_name(self) -> Optional[str]:
        return "pd"

    def __str__(self) -> str:
        lines = [f"#N canvas {self.canvas};"]
        for elem in self.elements:
            lines.append(str(elem))
        if self.restore:
            lines.append(str(self.restore))
        return "\n".join(lines)


@dataclass
class PdPatch:
    """Root AST node representing a complete PureData patch.

    Attributes
    ----------
    preamble : list of PdRaw
        Statements that appear before the ``#N canvas`` line.  Pd writes data
        structure templates (``#N struct``) there.  Kept separate so they
        serialize back above the canvas line where they belong.
    """

    canvas: CanvasProperties
    elements: List[PdElement] = field(default_factory=list)
    preamble: List["PdRaw"] = field(default_factory=list)

    def __str__(self) -> str:
        return serialize(self)

    def get_objects(
        self,
    ) -> List[
        Union[
            PdObj,
            PdMsg,
            PdFloatAtom,
            PdSymbolAtom,
            PdBng,
            PdTgl,
            PdNbx,
            PdVsl,
            PdHsl,
            PdVradio,
            PdHradio,
            PdCnv,
            PdVu,
            PdSubpatch,
        ]
    ]:
        """Get all connectable objects (excludes connections, arrays, coords, and declares).

        Returns
        -------
        list
            All elements that occupy an object index in PureData's connection
            numbering scheme.
        """
        return [
            e
            for e in self.elements
            if isinstance(
                e,
                (
                    PdObj,
                    PdMsg,
                    PdFloatAtom,
                    PdSymbolAtom,
                    PdBng,
                    PdTgl,
                    PdNbx,
                    PdVsl,
                    PdHsl,
                    PdVradio,
                    PdHradio,
                    PdCnv,
                    PdVu,
                    PdSubpatch,
                ),
            )
        ]

    def get_connections(self) -> List[PdConnect]:
        """Get all connections in the patch."""
        return [e for e in self.elements if isinstance(e, PdConnect)]


# Parser


class ParseError(Exception):
    """Raised when parsing a PureData file fails."""

    pass


class UnsupportedElementWarning(UserWarning):
    """Warning issued when converting to the builder API would lose an element.

    Statements the builder does not model -- data structure templates, scalars,
    array data, box widths -- are carried verbatim by ``Raw``, ``Declare`` and
    ``Coords`` nodes, so they no longer raise this. It is left for a connection
    whose endpoint has no builder node at all.
    """

    pass


# Atom separators in Pd's binbuf format.  Newlines count: ``binbuf_write`` wraps
# long statements across physical lines with no continuation marker, so a newline
# inside a statement separates atoms exactly like a space does.
_ATOM_SEPARATORS = " \t\n\r\f\v"


def _tokenize(text: str) -> List[str]:
    """Tokenize a PureData line, respecting escaped characters and commas."""
    tokens = []
    current = []
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\" and i + 1 < len(text):
            # Escaped character - keep the backslash and next char
            current.append(char)
            current.append(text[i + 1])
            i += 2
        elif char in _ATOM_SEPARATORS:
            if current:
                tokens.append("".join(current))
                current = []
            i += 1
        elif char == ";":
            if current:
                tokens.append("".join(current))
                current = []
            # Don't include trailing semicolon in tokens
            i += 1
        else:
            current.append(char)
            i += 1
    if current:
        tokens.append("".join(current))
    return tokens


def _parse_int(s: str, default: int = 0) -> int:
    """Parse an integer, returning default on failure."""
    try:
        return int(s)
    except (ValueError, TypeError):
        return default


def _parse_float(s: str, default: float = 0.0) -> float:
    """Parse a float, returning default on failure."""
    try:
        return float(s)
    except (ValueError, TypeError):
        return default


def _parse_color(s: str, default: IemColor) -> IemColor:
    """Parse an IEM GUI colour.

    Pd >= 0.47 writes colours as ``#rrggbb`` hex strings; older versions use a
    packed negative integer.  The lexeme is kept as-is so the serializer can
    write back whichever form the file used.
    """
    if s.startswith("#"):
        return s
    try:
        return int(s)
    except (ValueError, TypeError):
        return default


def _parse_canvas(tokens: List[str]) -> CanvasProperties:
    """Parse #N canvas line."""
    # #N canvas x y width height [name open_on_load | font_size]
    if len(tokens) < 6:
        raise ParseError(f"Invalid canvas line: {tokens}")

    x = _parse_int(tokens[2])
    y = _parse_int(tokens[3])
    width = _parse_int(tokens[4])
    height = _parse_int(tokens[5])

    # Check if this is a subpatch (has name) or main patch (has font_size)
    if len(tokens) >= 8:
        # Subpatch: name and open_on_load
        name = tokens[6]
        open_on_load = _parse_int(tokens[7]) if len(tokens) > 7 else 0
        return CanvasProperties(x, y, width, height, 10, name, open_on_load)
    else:
        # Main patch: font_size
        font_size = _parse_int(tokens[6]) if len(tokens) > 6 else 10
        return CanvasProperties(x, y, width, height, font_size)


def _parse_obj(tokens: List[str]) -> PdElement:
    """Parse #X obj line."""
    # #X obj x y class_name [args...]
    if len(tokens) < 5:
        raise ParseError(f"Invalid obj line: {tokens}")

    pos = Position(_parse_int(tokens[2]), _parse_int(tokens[3]))
    class_name = tokens[4]
    args = tuple(tokens[5:]) if len(tokens) > 5 else ()

    # Check for special GUI objects
    if class_name == "bng" and len(args) >= 14:
        return PdBng(
            position=pos,
            size=_parse_int(args[0], 15),
            hold=_parse_int(args[1], 250),
            interrupt=_parse_int(args[2], 50),
            init=_parse_int(args[3], 0),
            send=args[4] if len(args) > 4 else "empty",
            receive=args[5] if len(args) > 5 else "empty",
            label=args[6] if len(args) > 6 else "empty",
            label_x=_parse_int(args[7], 17) if len(args) > 7 else 17,
            label_y=_parse_int(args[8], 7) if len(args) > 8 else 7,
            font=_parse_int(args[9], 0) if len(args) > 9 else 0,
            font_size=_parse_int(args[10], 10) if len(args) > 10 else 10,
            bg_color=_parse_color(args[11], -262144) if len(args) > 11 else -262144,
            fg_color=_parse_color(args[12], -1) if len(args) > 12 else -1,
            label_color=_parse_color(args[13], -1) if len(args) > 13 else -1,
        )
    # A tgl line carries 14 values: size, init, send, receive, label, label_x,
    # label_y, font, font_size, bg, fg, label_color, init_value, default_value.
    elif class_name == "tgl" and len(args) >= 14:
        return PdTgl(
            position=pos,
            size=_parse_int(args[0], 15),
            init=_parse_int(args[1], 0),
            send=args[2] if len(args) > 2 else "empty",
            receive=args[3] if len(args) > 3 else "empty",
            label=args[4] if len(args) > 4 else "empty",
            label_x=_parse_int(args[5], 17) if len(args) > 5 else 17,
            label_y=_parse_int(args[6], 7) if len(args) > 6 else 7,
            font=_parse_int(args[7], 0) if len(args) > 7 else 0,
            font_size=_parse_int(args[8], 10) if len(args) > 8 else 10,
            bg_color=_parse_color(args[9], -262144) if len(args) > 9 else -262144,
            fg_color=_parse_color(args[10], -1) if len(args) > 10 else -1,
            label_color=_parse_color(args[11], -1) if len(args) > 11 else -1,
            init_value=_parse_int(args[12], 0) if len(args) > 12 else 0,
            default_value=_parse_int(args[13], 0) if len(args) > 13 else 0,
        )

    elif class_name == "nbx" and len(args) >= 18:
        return PdNbx(
            position=pos,
            width=_parse_int(args[0], 5),
            height=_parse_int(args[1], 14),
            min_val=_parse_float(args[2], -1e37),
            max_val=_parse_float(args[3], 1e37),
            log_flag=_parse_int(args[4], 0),
            init=_parse_int(args[5], 0),
            send=args[6] if len(args) > 6 else "empty",
            receive=args[7] if len(args) > 7 else "empty",
            label=args[8] if len(args) > 8 else "empty",
            label_x=_parse_int(args[9], 0),
            label_y=_parse_int(args[10], -8),
            font=_parse_int(args[11], 0),
            font_size=_parse_int(args[12], 10),
            bg_color=_parse_color(args[13], -262144),
            fg_color=_parse_color(args[14], -1),
            label_color=_parse_color(args[15], -1),
            init_value=_parse_float(args[16], 0.0),
            log_height=_parse_int(args[17], 256),
        )

    elif class_name == "vsl" and len(args) >= 18:
        return PdVsl(
            position=pos,
            width=_parse_int(args[0], 15),
            height=_parse_int(args[1], 128),
            min_val=_parse_float(args[2], 0.0),
            max_val=_parse_float(args[3], 127.0),
            log_flag=_parse_int(args[4], 0),
            init=_parse_int(args[5], 0),
            send=args[6] if len(args) > 6 else "empty",
            receive=args[7] if len(args) > 7 else "empty",
            label=args[8] if len(args) > 8 else "empty",
            label_x=_parse_int(args[9], 0),
            label_y=_parse_int(args[10], -9),
            font=_parse_int(args[11], 0),
            font_size=_parse_int(args[12], 10),
            bg_color=_parse_color(args[13], -262144),
            fg_color=_parse_color(args[14], -1),
            label_color=_parse_color(args[15], -1),
            init_value=_parse_float(args[16], 0.0),
            steady=_parse_int(args[17], 1),
        )

    elif class_name == "hsl" and len(args) >= 18:
        return PdHsl(
            position=pos,
            width=_parse_int(args[0], 128),
            height=_parse_int(args[1], 15),
            min_val=_parse_float(args[2], 0.0),
            max_val=_parse_float(args[3], 127.0),
            log_flag=_parse_int(args[4], 0),
            init=_parse_int(args[5], 0),
            send=args[6] if len(args) > 6 else "empty",
            receive=args[7] if len(args) > 7 else "empty",
            label=args[8] if len(args) > 8 else "empty",
            label_x=_parse_int(args[9], -2),
            label_y=_parse_int(args[10], -8),
            font=_parse_int(args[11], 0),
            font_size=_parse_int(args[12], 10),
            bg_color=_parse_color(args[13], -262144),
            fg_color=_parse_color(args[14], -1),
            label_color=_parse_color(args[15], -1),
            init_value=_parse_float(args[16], 0.0),
            steady=_parse_int(args[17], 1),
        )

    elif class_name == "vradio" and len(args) >= 15:
        return PdVradio(
            position=pos,
            size=_parse_int(args[0], 15),
            new_old=_parse_int(args[1], 0),
            init=_parse_int(args[2], 0),
            number=_parse_int(args[3], 8),
            send=args[4] if len(args) > 4 else "empty",
            receive=args[5] if len(args) > 5 else "empty",
            label=args[6] if len(args) > 6 else "empty",
            label_x=_parse_int(args[7], 0),
            label_y=_parse_int(args[8], -8),
            font=_parse_int(args[9], 0),
            font_size=_parse_int(args[10], 10),
            bg_color=_parse_color(args[11], -262144),
            fg_color=_parse_color(args[12], -1),
            label_color=_parse_color(args[13], -1),
            init_value=_parse_int(args[14], 0),
        )

    elif class_name == "hradio" and len(args) >= 15:
        return PdHradio(
            position=pos,
            size=_parse_int(args[0], 15),
            new_old=_parse_int(args[1], 0),
            init=_parse_int(args[2], 0),
            number=_parse_int(args[3], 8),
            send=args[4] if len(args) > 4 else "empty",
            receive=args[5] if len(args) > 5 else "empty",
            label=args[6] if len(args) > 6 else "empty",
            label_x=_parse_int(args[7], 0),
            label_y=_parse_int(args[8], -8),
            font=_parse_int(args[9], 0),
            font_size=_parse_int(args[10], 10),
            bg_color=_parse_color(args[11], -262144),
            fg_color=_parse_color(args[12], -1),
            label_color=_parse_color(args[13], -1),
            init_value=_parse_int(args[14], 0),
        )

    elif class_name == "cnv" and len(args) >= 13:
        return PdCnv(
            position=pos,
            size=_parse_int(args[0], 15),
            width=_parse_int(args[1], 100),
            height=_parse_int(args[2], 60),
            send=args[3] if len(args) > 3 else "empty",
            receive=args[4] if len(args) > 4 else "empty",
            label=args[5] if len(args) > 5 else "empty",
            label_x=_parse_int(args[6], 20),
            label_y=_parse_int(args[7], 12),
            font=_parse_int(args[8], 0),
            font_size=_parse_int(args[9], 14),
            bg_color=_parse_color(args[10], -233017),
            label_color=_parse_color(args[11], -1),
        )

    elif class_name == "vu" and len(args) >= 12:
        return PdVu(
            position=pos,
            width=_parse_int(args[0], 15),
            height=_parse_int(args[1], 120),
            receive=args[2] if len(args) > 2 else "empty",
            label=args[3] if len(args) > 3 else "empty",
            label_x=_parse_int(args[4], -1),
            label_y=_parse_int(args[5], -8),
            font=_parse_int(args[6], 0),
            font_size=_parse_int(args[7], 10),
            bg_color=_parse_color(args[8], -262144),
            label_color=_parse_color(args[9], -1),
            scale=_parse_int(args[10], 1),
        )

    return PdObj(pos, class_name, args)


def _parse_msg(tokens: List[str]) -> PdMsg:
    """Parse #X msg line."""
    # #X msg x y content...
    if len(tokens) < 4:
        raise ParseError(f"Invalid msg line: {tokens}")

    pos = Position(_parse_int(tokens[2]), _parse_int(tokens[3]))
    content = " ".join(tokens[4:]) if len(tokens) > 4 else ""
    return PdMsg(pos, content)


def _parse_floatatom(tokens: List[str]) -> PdFloatAtom:
    """Parse #X floatatom line."""
    # #X floatatom x y width lower upper label_pos label receive send
    if len(tokens) < 4:
        raise ParseError(f"Invalid floatatom line: {tokens}")

    pos = Position(_parse_int(tokens[2]), _parse_int(tokens[3]))
    width = _parse_int(tokens[4], 5) if len(tokens) > 4 else 5
    lower = _parse_float(tokens[5], 0) if len(tokens) > 5 else 0
    upper = _parse_float(tokens[6], 0) if len(tokens) > 6 else 0
    label_pos = _parse_int(tokens[7], 0) if len(tokens) > 7 else 0
    label = tokens[8] if len(tokens) > 8 else "-"
    receive = tokens[9] if len(tokens) > 9 else "-"
    send = tokens[10] if len(tokens) > 10 else "-"
    # Pd >= 0.52 appends a per-box font size; older files stop at the send symbol.
    font_size = _parse_int(tokens[11], 0) if len(tokens) > 11 else None

    return PdFloatAtom(pos, width, lower, upper, label_pos, label, receive, send, font_size)


def _parse_symbolatom(tokens: List[str]) -> PdSymbolAtom:
    """Parse #X symbolatom line."""
    if len(tokens) < 4:
        raise ParseError(f"Invalid symbolatom line: {tokens}")

    pos = Position(_parse_int(tokens[2]), _parse_int(tokens[3]))
    width = _parse_int(tokens[4], 10) if len(tokens) > 4 else 10
    lower = _parse_float(tokens[5], 0) if len(tokens) > 5 else 0
    upper = _parse_float(tokens[6], 0) if len(tokens) > 6 else 0
    label_pos = _parse_int(tokens[7], 0) if len(tokens) > 7 else 0
    label = tokens[8] if len(tokens) > 8 else "-"
    receive = tokens[9] if len(tokens) > 9 else "-"
    send = tokens[10] if len(tokens) > 10 else "-"
    # Pd >= 0.52 appends a per-box font size; older files stop at the send symbol.
    font_size = _parse_int(tokens[11], 0) if len(tokens) > 11 else None

    return PdSymbolAtom(pos, width, lower, upper, label_pos, label, receive, send, font_size)


def _parse_text(tokens: List[str]) -> PdText:
    """Parse #X text line."""
    if len(tokens) < 4:
        raise ParseError(f"Invalid text line: {tokens}")

    pos = Position(_parse_int(tokens[2]), _parse_int(tokens[3]))
    content = " ".join(tokens[4:]) if len(tokens) > 4 else ""
    return PdText(pos, content)


def _parse_array(tokens: List[str]) -> PdArray:
    """Parse #X array line."""
    # #X array name size dtype save_flag
    if len(tokens) < 5:
        raise ParseError(f"Invalid array line: {tokens}")

    name = tokens[2]
    size = _parse_int(tokens[3])
    dtype = tokens[4] if len(tokens) > 4 else "float"
    save_flag = _parse_int(tokens[5], 0) if len(tokens) > 5 else 0

    return PdArray(name, size, dtype, save_flag)


def _parse_connect(tokens: List[str]) -> PdConnect:
    """Parse #X connect line."""
    # #X connect source_id outlet_id sink_id inlet_id
    if len(tokens) < 6:
        raise ParseError(f"Invalid connect line: {tokens}")

    return PdConnect(
        _parse_int(tokens[2]),
        _parse_int(tokens[3]),
        _parse_int(tokens[4]),
        _parse_int(tokens[5]),
    )


def _parse_coords(tokens: List[str]) -> PdCoords:
    """Parse a ``#X coords`` line in either its seven- or nine-value form."""
    if len(tokens) < 9:
        raise ParseError(f"Invalid coords line: {tokens}")

    has_margins = len(tokens) > 10
    return PdCoords(
        x_from=_parse_float(tokens[2]),
        y_from=_parse_float(tokens[3]),
        x_to=_parse_float(tokens[4]),
        y_to=_parse_float(tokens[5]),
        width=_parse_int(tokens[6]),
        height=_parse_int(tokens[7]),
        graph_on_parent=_parse_int(tokens[8], 1),
        x_margin=_parse_int(tokens[9], 0) if has_margins else None,
        y_margin=_parse_int(tokens[10], 0) if has_margins else None,
    )


def _parse_declare(tokens: List[str]) -> PdDeclare:
    """Parse #X declare line."""
    # #X declare [-path val]... [-lib val]... [-stdpath] [-stdlib]
    paths: List[str] = []
    libs: List[str] = []
    stdpath = False
    stdlib = False
    i = 2  # skip "#X" and "declare"
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-path" and i + 1 < len(tokens):
            paths.append(tokens[i + 1])
            i += 2
        elif tok == "-lib" and i + 1 < len(tokens):
            libs.append(tokens[i + 1])
            i += 2
        elif tok == "-stdpath":
            stdpath = True
            # -stdpath takes a value (a path relative to Pd's standard directory)
            i += 2 if i + 1 < len(tokens) else 1
        elif tok == "-stdlib":
            stdlib = True
            i += 2 if i + 1 < len(tokens) else 1
        else:
            i += 1
    return PdDeclare(
        paths=tuple(paths),
        libs=tuple(libs),
        stdpath=stdpath,
        stdlib=stdlib,
        args=tuple(tokens[2:]),
    )


def _parse_restore(tokens: List[str]) -> PdRestore:
    """Parse a ``#X restore`` line.

    Two forms occur: ``#X restore <x> <y> pd <name>;`` closes a subpatch and
    ``#X restore <x> <y> graph;`` closes an array/graph canvas.
    """
    if len(tokens) < 5:
        raise ParseError(f"Invalid restore line: {tokens}")

    pos = Position(_parse_int(tokens[2]), _parse_int(tokens[3]))
    kind = tokens[4]
    name = " ".join(tokens[5:]) if len(tokens) > 5 else ""
    return PdRestore(pos, name, kind)


def _preprocess(content: str) -> str:
    """Preprocess PureData file content.

    Handles line continuations (backslash at end of line) and
    normalizes line endings.
    """
    # Normalize line endings
    content = content.replace("\r\n", "\n").replace("\r", "\n")

    # Handle line continuations
    content = content.replace("\\\n", "")

    return content


def _split_statements(content: str) -> List[str]:
    """Split content into individual PureData statements.

    Statements end with semicolons, but semicolons can be escaped.
    """
    statements = []
    current = []
    i = 0

    while i < len(content):
        char = content[i]
        if char == "\\" and i + 1 < len(content):
            # Escaped character
            current.append(char)
            current.append(content[i + 1])
            i += 2
        elif char == ";":
            current.append(char)
            stmt = "".join(current).strip()
            if stmt:
                statements.append(stmt)
            current = []
            i += 1
        else:
            current.append(char)
            i += 1

    # Handle trailing content without semicolon
    remaining = "".join(current).strip()
    if remaining:
        statements.append(remaining)

    return statements


# Unmodelled ``#X`` commands that Pd still counts as objects on the canvas.
# Getting this right matters because ``#X connect`` indices are object indices.
_RAW_OBJECT_COMMANDS = frozenset({"scalar", "listbox"})


def _raw_text(stmt: str) -> str:
    """Strip the trailing semicolon from a statement so PdRaw can re-add it."""
    return stmt[:-1].rstrip() if stmt.endswith(";") else stmt


def parse(content: str) -> PdPatch:
    """Parse PureData patch content into an AST.

    Parameters
    ----------
    content : str
        The content of a .pd file

    Returns
    -------
    PdPatch
        The parsed AST

    Raises
    ------
    ParseError
        If the content cannot be parsed
    """
    content = _preprocess(content)
    statements = _split_statements(content)

    if not statements:
        raise ParseError("Empty patch file")

    # Parse using a stack for nested subpatches
    patch_stack: List[Tuple[CanvasProperties, List[PdElement]]] = []
    current_canvas: Optional[CanvasProperties] = None
    current_elements: List[PdElement] = []
    preamble: List[PdRaw] = []

    for stmt in statements:
        tokens = _tokenize(stmt)
        if not tokens:
            continue

        directive = tokens[0] if tokens else ""
        cmd = tokens[1] if len(tokens) > 1 else ""

        if directive == "#N" and cmd == "canvas":
            canvas = _parse_canvas(tokens)
            if current_canvas is not None:
                # Starting a subpatch - push current state
                patch_stack.append((current_canvas, current_elements))
                current_elements = []
            current_canvas = canvas

        elif directive == "#N" or directive == "#A":
            # Data-structure templates (#N struct) and array data (#A ...).
            # Neither is modelled; keep the statement verbatim so it survives
            # a round trip.  Neither occupies a #X connect index.  Pd writes
            # struct templates above the canvas line, so those go in the preamble.
            raw = PdRaw(_raw_text(stmt))
            if current_canvas is None:
                preamble.append(raw)
            else:
                current_elements.append(raw)

        elif directive == "#X":
            if current_canvas is None:
                raise ParseError(f"Element before canvas: {stmt}")

            if cmd == "obj":
                current_elements.append(_parse_obj(tokens))
            elif cmd == "msg":
                current_elements.append(_parse_msg(tokens))
            elif cmd == "floatatom":
                current_elements.append(_parse_floatatom(tokens))
            elif cmd == "symbolatom":
                current_elements.append(_parse_symbolatom(tokens))
            elif cmd == "text":
                current_elements.append(_parse_text(tokens))
            elif cmd == "array":
                current_elements.append(_parse_array(tokens))
            elif cmd == "connect":
                current_elements.append(_parse_connect(tokens))
            elif cmd == "coords":
                current_elements.append(_parse_coords(tokens))
            elif cmd == "declare":
                current_elements.append(_parse_declare(tokens))
            elif cmd == "restore":
                # End of subpatch
                restore = _parse_restore(tokens)
                subpatch = PdSubpatch(current_canvas, current_elements, restore)

                if patch_stack:
                    # Pop parent state
                    current_canvas, current_elements = patch_stack.pop()
                    current_elements.append(subpatch)
                else:
                    raise ParseError("Restore without matching canvas")
            elif cmd == "pop":
                # Older patches close a canvas with "#X pop" instead of
                # "#X restore". Ignoring it left the canvas on the stack, so
                # everything after it was parsed into the wrong subpatch.
                subpatch = PdSubpatch(
                    current_canvas, current_elements, PdRestore(Position(0, 0), "", "pop")
                )
                if patch_stack:
                    current_canvas, current_elements = patch_stack.pop()
                    current_elements.append(subpatch)
                else:
                    raise ParseError("Pop without matching canvas")
            else:
                # Anything outside the modelled subset is preserved verbatim
                # rather than guessed at.  Rewriting an unrecognised directive
                # as an object box produces a file that loads but is wrong.
                current_elements.append(
                    PdRaw(_raw_text(stmt), is_object=cmd in _RAW_OBJECT_COMMANDS)
                )

    if current_canvas is None:
        raise ParseError("No canvas found in patch")

    return PdPatch(current_canvas, current_elements, preamble)


def parse_file(filepath: str) -> PdPatch:
    """Parse a PureData file into an AST.

    Parameters
    ----------
    filepath : str
        Path to the .pd file

    Returns
    -------
    PdPatch
        The parsed AST
    """
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()
    return parse(content)


# Serializer


def serialize(patch: PdPatch) -> str:
    """Serialize a PdPatch AST back to PureData format.

    Parameters
    ----------
    patch : PdPatch
        The AST to serialize

    Returns
    -------
    str
        The PureData file content
    """
    lines = [str(raw) for raw in patch.preamble]
    lines.append(f"#N canvas {patch.canvas};")

    for elem in patch.elements:
        if isinstance(elem, PdSubpatch):
            lines.append(_serialize_subpatch(elem))
        else:
            lines.append(str(elem))

    return "\n".join(lines)


def _serialize_subpatch(subpatch: PdSubpatch) -> str:
    """Serialize a subpatch."""
    lines = [f"#N canvas {subpatch.canvas};"]

    for elem in subpatch.elements:
        if isinstance(elem, PdSubpatch):
            lines.append(_serialize_subpatch(elem))
        else:
            lines.append(str(elem))

    if subpatch.restore:
        lines.append(str(subpatch.restore))

    return "\n".join(lines)


def serialize_to_file(patch: PdPatch, filepath: str) -> None:
    """Serialize a PdPatch AST to a file.

    Parameters
    ----------
    patch : PdPatch
        The AST to serialize
    filepath : str
        Path to the output .pd file
    """
    content = serialize(patch)
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)


# Bridge functions between builder API and AST


def from_builder(patch: "api.Patcher") -> PdPatch:
    """Convert a builder Patcher to an AST PdPatch.

    Parameters
    ----------
    patch : api.Patcher
        A patch created using the builder API

    Returns
    -------
    PdPatch
        The equivalent AST representation
    """
    from . import api

    canvas = CanvasProperties(
        patch.canvas_x,
        patch.canvas_y,
        patch.canvas_width,
        patch.canvas_height,
        patch.font_size,
    )
    elements: List[PdElement] = []
    # Carried statements PureData wrote below the #X connect block.
    trailing: List[PdElement] = []

    for node in patch.nodes:
        if isinstance(node, api.Obj):
            # The parser's tokenizer, not str.split(): a plain whitespace split
            # eats an escaped trailing space, rewriting the object's last atom.
            tokens = _tokenize(node.parameters["text"])
            class_name = tokens[0] if tokens else ""
            args = tuple(tokens[1:])
            pos = Position(node.parameters["x_pos"], node.parameters["y_pos"])
            elements.append(PdObj(pos, class_name, args))

        elif isinstance(node, api.Comment):
            pos = Position(node.parameters["x_pos"], node.parameters["y_pos"])
            elements.append(PdText(pos, node.parameters["content"]))

        elif isinstance(node, api.Msg):
            pos = Position(node.parameters["x_pos"], node.parameters["y_pos"])
            elements.append(PdMsg(pos, node.parameters["text"]))

        elif isinstance(node, api.Float):
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            elements.append(
                PdFloatAtom(
                    pos,
                    p["width"],
                    p["lower_limit"],
                    p["upper_limit"],
                    p["label_pos"],
                    p["label"],
                    p["receive"],
                    p["send"],
                    p["font_size"],
                )
            )

        elif isinstance(node, (api.Raw, api.Declare, api.Coords)):
            if isinstance(node, api.Raw):
                carried: PdElement = PdRaw(node.parameters["text"], node.parameters["is_object"])
            elif isinstance(node, api.Declare):
                carried = node.parameters["declare"]
            else:
                carried = node.parameters["coords"]
            (trailing if node.after_connections else elements).append(carried)

        elif isinstance(node, api.Array):
            p = node.parameters
            elements.append(PdArray(p["name"], p["length"], p["element_type"], p["save_flag"]))

        elif isinstance(node, api.Subpatch):
            # Recursively convert subpatch
            inner_ast = from_builder(node.src)
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            subpatch_canvas = CanvasProperties(
                p["canvas_x"],
                p["canvas_y"],
                node.canvas_width,
                node.canvas_height,
                p["canvas_font_size"],
                p["canvas_name"],
                p["open_on_load"],
            )
            kind = p.get("restore_kind") or ("graph" if p.get("is_graph") else "pd")
            restore = PdRestore(pos, "" if kind == "graph" else p["name"], kind)
            inner_elements = list(inner_ast.elements)
            carries_own_coords = any(isinstance(e, PdCoords) for e in inner_elements)
            if p["graph_on_parent"] and not carries_own_coords:
                rect = p.get("gop_rect", (0, 1, 1, 0))
                margins = p.get("gop_margins", (0, 0))
                inner_elements.append(
                    PdCoords(
                        rect[0],
                        rect[1],
                        rect[2],
                        rect[3],
                        p["gop_width"],
                        p["gop_height"],
                        2 if p["hide_name"] else 1,
                        None if margins is None else margins[0],
                        None if margins is None else margins[1],
                    )
                )
            elements.append(PdSubpatch(subpatch_canvas, inner_elements, restore))

        elif isinstance(node, api.Bang):
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            elements.append(
                PdBng(
                    pos,
                    p["size"],
                    p["hold"],
                    p["interrupt"],
                    p["init"],
                    p["send"],
                    p["receive"],
                    p["label"],
                    p["label_x"],
                    p["label_y"],
                    p["font"],
                    p["font_size"],
                    p["bg_color"],
                    p["fg_color"],
                    p["label_color"],
                )
            )

        elif isinstance(node, api.Toggle):
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            elements.append(
                PdTgl(
                    pos,
                    p["size"],
                    p["init"],
                    p["send"],
                    p["receive"],
                    p["label"],
                    p["label_x"],
                    p["label_y"],
                    p["font"],
                    p["font_size"],
                    p["bg_color"],
                    p["fg_color"],
                    p["label_color"],
                    p["init_value"],
                    p["default_value"],
                )
            )

        elif isinstance(node, api.Symbol):
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            elements.append(
                PdSymbolAtom(
                    pos,
                    p["width"],
                    p["lower_limit"],
                    p["upper_limit"],
                    p["label_pos"],
                    p["label"],
                    p["receive"],
                    p["send"],
                    p["font_size"],
                )
            )

        elif isinstance(node, api.NumberBox):
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            elements.append(
                PdNbx(
                    pos,
                    p["width"],
                    p["height"],
                    p["min_val"],
                    p["max_val"],
                    p["log_flag"],
                    p["init"],
                    p["send"],
                    p["receive"],
                    p["label"],
                    p["label_x"],
                    p["label_y"],
                    p["font"],
                    p["font_size"],
                    p["bg_color"],
                    p["fg_color"],
                    p["label_color"],
                    p["init_value"],
                    p["log_height"],
                )
            )

        elif isinstance(node, api.VSlider):
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            elements.append(
                PdVsl(
                    pos,
                    p["width"],
                    p["height"],
                    p["min_val"],
                    p["max_val"],
                    p["log_flag"],
                    p["init"],
                    p["send"],
                    p["receive"],
                    p["label"],
                    p["label_x"],
                    p["label_y"],
                    p["font"],
                    p["font_size"],
                    p["bg_color"],
                    p["fg_color"],
                    p["label_color"],
                    p["init_value"],
                    p["steady"],
                )
            )

        elif isinstance(node, api.HSlider):
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            elements.append(
                PdHsl(
                    pos,
                    p["width"],
                    p["height"],
                    p["min_val"],
                    p["max_val"],
                    p["log_flag"],
                    p["init"],
                    p["send"],
                    p["receive"],
                    p["label"],
                    p["label_x"],
                    p["label_y"],
                    p["font"],
                    p["font_size"],
                    p["bg_color"],
                    p["fg_color"],
                    p["label_color"],
                    p["init_value"],
                    p["steady"],
                )
            )

        elif isinstance(node, api.VRadio):
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            elements.append(
                PdVradio(
                    pos,
                    p["size"],
                    p["new_old"],
                    p["init"],
                    p["number"],
                    p["send"],
                    p["receive"],
                    p["label"],
                    p["label_x"],
                    p["label_y"],
                    p["font"],
                    p["font_size"],
                    p["bg_color"],
                    p["fg_color"],
                    p["label_color"],
                    p["init_value"],
                )
            )

        elif isinstance(node, api.HRadio):
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            elements.append(
                PdHradio(
                    pos,
                    p["size"],
                    p["new_old"],
                    p["init"],
                    p["number"],
                    p["send"],
                    p["receive"],
                    p["label"],
                    p["label_x"],
                    p["label_y"],
                    p["font"],
                    p["font_size"],
                    p["bg_color"],
                    p["fg_color"],
                    p["label_color"],
                    p["init_value"],
                )
            )

        elif isinstance(node, api.Canvas):
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            elements.append(
                PdCnv(
                    pos,
                    p["size"],
                    p["width"],
                    p["height"],
                    p["send"],
                    p["receive"],
                    p["label"],
                    p["label_x"],
                    p["label_y"],
                    p["font"],
                    p["font_size"],
                    p["bg_color"],
                    p["label_color"],
                )
            )

        elif isinstance(node, api.VU):
            p = node.parameters
            pos = Position(p["x_pos"], p["y_pos"])
            elements.append(
                PdVu(
                    pos,
                    p["width"],
                    p["height"],
                    p["receive"],
                    p["label"],
                    p["label_x"],
                    p["label_y"],
                    p["font"],
                    p["font_size"],
                    p["bg_color"],
                    p["label_color"],
                    p["scale"],
                )
            )

    # Add connections
    for source, outlet, sink, inlet in patch._connect_tuples():
        elements.append(PdConnect(source, outlet, sink, inlet))
    elements.extend(trailing)

    return PdPatch(canvas, elements, [PdRaw(line) for line in patch.preamble])


def to_builder(ast: PdPatch, registry: Optional["api.ObjectRegistry"] = None) -> "api.Patcher":
    """Convert an AST PdPatch to a builder Patcher.

    Parameters
    ----------
    ast : PdPatch
        An AST patch
    registry : mapping, optional
        Extra ``name -> (num_inlets, num_outlets)`` entries for objects the
        built-in registry does not know, such as ``discover_externals()``.
        Passed to every subpatch.

    Returns
    -------
    api.Patcher
        A builder Patcher that can be modified

    Notes
    -----
    This creates a new Patcher with absolute positioning
    (new_row and new_col are not used).
    """
    from . import api

    # The object registry cannot know the arity of externals, abstractions, or
    # objects it has no entry for. A patch PureData accepts must still be
    # representable here, so out-of-range indices warn rather than raise.
    patch = api.Patcher(
        validate_links=False,
        registry=registry,
        canvas_x=ast.canvas.x,
        canvas_y=ast.canvas.y,
        canvas_width=ast.canvas.width,
        canvas_height=ast.canvas.height,
        font_size=ast.canvas.font_size,
    )

    patch.preamble = [raw.text for raw in ast.preamble]

    # First pass: create all nodes (non-connections)
    node_map: List[Optional[api.Node]] = []  # Track nodes for linking
    node: api.Node
    # PureData writes canvas properties below the #X connect block. A carried
    # statement remembers which side of it that block it came from.
    seen_connect = False
    for elem in ast.elements:
        if isinstance(elem, PdObj):
            # elem.text is already in PureData's escaped form; escaping it a
            # second time would corrupt every escaped semicolon, comma and
            # dollar-argument in the patch.
            node = patch.add(elem.text, x_pos=elem.position.x, y_pos=elem.position.y, escaped=True)
            node_map.append(node)

        elif isinstance(elem, PdMsg):
            node = patch.add_msg(
                elem.content, x_pos=elem.position.x, y_pos=elem.position.y, escaped=True
            )
            node_map.append(node)

        elif isinstance(elem, PdFloatAtom):
            node = api.Float(
                elem.position.x,
                elem.position.y,
                width=elem.width,
                lower_limit=elem.lower_limit,
                upper_limit=elem.upper_limit,
                label_pos=elem.label_pos,
                label=elem.label,
                receive=elem.receive,
                send=elem.send,
                font_size=elem.font_size,
            )
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdSymbolAtom):
            node = api.Symbol(
                elem.position.x,
                elem.position.y,
                width=elem.width,
                lower_limit=elem.lower_limit,
                upper_limit=elem.upper_limit,
                label_pos=elem.label_pos,
                label=elem.label,
                receive=elem.receive,
                send=elem.send,
                font_size=elem.font_size,
            )
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdText):
            node = api.Comment(elem.position.x, elem.position.y, elem.content, escaped=True)
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdArray):
            node = patch.add_array(elem.name, elem.size, elem.dtype, elem.save_flag)
            node_map.append(node)

        elif isinstance(elem, PdSubpatch):
            name = elem.restore.name if elem.restore else "subpatch"
            pos = elem.restore.position if elem.restore else Position(0, 0)
            # Extract GOP settings from PdCoords if present
            gop_kwargs: dict[str, Any] = {}
            for sub_elem in elem.elements:
                if isinstance(sub_elem, PdCoords) and sub_elem.graph_on_parent >= 1:
                    gop_kwargs["graph_on_parent"] = True
                    gop_kwargs["hide_name"] = sub_elem.hide_name
                    gop_kwargs["gop_width"] = sub_elem.width
                    gop_kwargs["gop_height"] = sub_elem.height
                    gop_kwargs["gop_rect"] = (
                        sub_elem.x_from,
                        sub_elem.y_from,
                        sub_elem.x_to,
                        sub_elem.y_to,
                    )
                    gop_kwargs["gop_margins"] = (
                        None
                        if sub_elem.x_margin is None and sub_elem.y_margin is None
                        else (sub_elem.x_margin or 0, sub_elem.y_margin or 0)
                    )
                    break
            # The folded coords stays in the recursion as a carried node: the
            # writers below regenerate one only when the inner patch has none,
            # which keeps a parsed coords at the line PureData wrote it on.
            inner_patch = to_builder(PdPatch(elem.canvas, elem.elements), registry)
            if elem.restore is not None and elem.restore.is_graph:
                gop_kwargs["is_graph"] = True
            node = patch.add_subpatch(
                name,
                inner_patch,
                x_pos=pos.x,
                y_pos=pos.y,
                canvas_width=elem.canvas.width,
                canvas_height=elem.canvas.height,
                canvas_x=elem.canvas.x,
                canvas_y=elem.canvas.y,
                canvas_name=elem.canvas.name if elem.canvas.name is not None else "(subpatch)",
                canvas_font_size=elem.canvas.font_size,
                open_on_load=elem.canvas.open_on_load,
                restore_kind=elem.restore.kind if elem.restore is not None else None,
                **gop_kwargs,
            )
            node_map.append(node)

        elif isinstance(elem, PdBng):
            node = api.Bang(
                elem.position.x,
                elem.position.y,
                size=elem.size,
                hold=elem.hold,
                interrupt=elem.interrupt,
                init=elem.init,
                send=elem.send,
                receive=elem.receive,
                label=elem.label,
                label_x=elem.label_x,
                label_y=elem.label_y,
                font=elem.font,
                font_size=elem.font_size,
                bg_color=elem.bg_color,
                fg_color=elem.fg_color,
                label_color=elem.label_color,
            )
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdTgl):
            node = api.Toggle(
                elem.position.x,
                elem.position.y,
                size=elem.size,
                init=elem.init,
                send=elem.send,
                receive=elem.receive,
                label=elem.label,
                label_x=elem.label_x,
                label_y=elem.label_y,
                font=elem.font,
                font_size=elem.font_size,
                bg_color=elem.bg_color,
                fg_color=elem.fg_color,
                label_color=elem.label_color,
                init_value=elem.init_value,
                default_value=elem.default_value,
            )
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdNbx):
            node = api.NumberBox(
                elem.position.x,
                elem.position.y,
                width=elem.width,
                height=elem.height,
                min_val=elem.min_val,
                max_val=elem.max_val,
                log_flag=elem.log_flag,
                init=elem.init,
                send=elem.send,
                receive=elem.receive,
                label=elem.label,
                label_x=elem.label_x,
                label_y=elem.label_y,
                font=elem.font,
                font_size=elem.font_size,
                bg_color=elem.bg_color,
                fg_color=elem.fg_color,
                label_color=elem.label_color,
                init_value=elem.init_value,
                log_height=elem.log_height,
            )
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdVsl):
            node = api.VSlider(
                elem.position.x,
                elem.position.y,
                width=elem.width,
                height=elem.height,
                min_val=elem.min_val,
                max_val=elem.max_val,
                log_flag=elem.log_flag,
                init=elem.init,
                send=elem.send,
                receive=elem.receive,
                label=elem.label,
                label_x=elem.label_x,
                label_y=elem.label_y,
                font=elem.font,
                font_size=elem.font_size,
                bg_color=elem.bg_color,
                fg_color=elem.fg_color,
                label_color=elem.label_color,
                init_value=elem.init_value,
                steady=elem.steady,
            )
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdHsl):
            node = api.HSlider(
                elem.position.x,
                elem.position.y,
                width=elem.width,
                height=elem.height,
                min_val=elem.min_val,
                max_val=elem.max_val,
                log_flag=elem.log_flag,
                init=elem.init,
                send=elem.send,
                receive=elem.receive,
                label=elem.label,
                label_x=elem.label_x,
                label_y=elem.label_y,
                font=elem.font,
                font_size=elem.font_size,
                bg_color=elem.bg_color,
                fg_color=elem.fg_color,
                label_color=elem.label_color,
                init_value=elem.init_value,
                steady=elem.steady,
            )
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdVradio):
            node = api.VRadio(
                elem.position.x,
                elem.position.y,
                size=elem.size,
                new_old=elem.new_old,
                init=elem.init,
                number=elem.number,
                send=elem.send,
                receive=elem.receive,
                label=elem.label,
                label_x=elem.label_x,
                label_y=elem.label_y,
                font=elem.font,
                font_size=elem.font_size,
                bg_color=elem.bg_color,
                fg_color=elem.fg_color,
                label_color=elem.label_color,
                init_value=elem.init_value,
            )
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdHradio):
            node = api.HRadio(
                elem.position.x,
                elem.position.y,
                size=elem.size,
                new_old=elem.new_old,
                init=elem.init,
                number=elem.number,
                send=elem.send,
                receive=elem.receive,
                label=elem.label,
                label_x=elem.label_x,
                label_y=elem.label_y,
                font=elem.font,
                font_size=elem.font_size,
                bg_color=elem.bg_color,
                fg_color=elem.fg_color,
                label_color=elem.label_color,
                init_value=elem.init_value,
            )
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdCnv):
            node = api.Canvas(
                elem.position.x,
                elem.position.y,
                size=elem.size,
                width=elem.width,
                height=elem.height,
                send=elem.send,
                receive=elem.receive,
                label=elem.label,
                label_x=elem.label_x,
                label_y=elem.label_y,
                font=elem.font,
                font_size=elem.font_size,
                bg_color=elem.bg_color,
                label_color=elem.label_color,
            )
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdVu):
            node = api.VU(
                elem.position.x,
                elem.position.y,
                width=elem.width,
                height=elem.height,
                receive=elem.receive,
                label=elem.label,
                label_x=elem.label_x,
                label_y=elem.label_y,
                font=elem.font,
                font_size=elem.font_size,
                bg_color=elem.bg_color,
                label_color=elem.label_color,
                scale=elem.scale,
            )
            patch.nodes.append(node)
            node_map.append(node)

        elif isinstance(elem, PdRaw):
            # The builder models no such statement, but it must still write back
            # what it read, so the text is carried verbatim.
            node = patch.add_raw(elem.text, elem.is_object, after_connections=seen_connect)
            # Only occupy a connect index if Pd counts the statement as an
            # object, otherwise every following index shifts.
            if elem.is_object:
                node_map.append(node)

        elif isinstance(elem, PdDeclare):
            # Not an object, so it consumes no connect index.
            patch.add_declare(elem, after_connections=seen_connect)

        elif isinstance(elem, PdCoords):
            # A subpatch strips the coords it folds into its own parameters
            # before recursing, so anything reaching here belongs to this canvas.
            patch.add_coords(elem, after_connections=seen_connect)

        elif isinstance(elem, PdConnect):
            # Not an object, and handled in the second pass.
            seen_connect = True

        else:
            node_map.append(None)  # Placeholder for unknown elements

    # Second pass: add connections using link()
    for elem in ast.elements:
        if isinstance(elem, PdConnect):
            source = node_map[elem.source_id] if elem.source_id < len(node_map) else None
            sink = node_map[elem.sink_id] if elem.sink_id < len(node_map) else None
            if source is not None and sink is not None:
                patch.link(source, sink, outlet=elem.outlet_id, inlet=elem.inlet_id)
            else:
                # An endpoint is an element the builder could not create.
                warnings.warn(
                    f"dropping connection {elem.source_id} {elem.outlet_id} "
                    f"{elem.sink_id} {elem.inlet_id}: an endpoint has no builder "
                    f"representation. Use the AST API to preserve it.",
                    UnsupportedElementWarning,
                    stacklevel=2,
                )

    return patch


# AST manipulation utilities


def transform(patch: PdPatch, transformer: ElementTransformer) -> PdPatch:
    """Apply a transformation function to all elements in a patch.

    Parameters
    ----------
    patch : PdPatch
        The patch to transform
    transformer : callable
        A function that takes a PdElement and returns a PdElement or None.
        If None is returned, the element is removed.
        See the ``ElementTransformer`` alias.

    Returns
    -------
    PdPatch
        A new patch with transformed elements
    """
    new_elements: List[PdElement] = []
    for elem in patch.elements:
        if isinstance(elem, PdSubpatch):
            # Recursively transform subpatch
            inner = transform(PdPatch(elem.canvas, elem.elements), transformer)
            transformed = transformer(PdSubpatch(elem.canvas, inner.elements, elem.restore))
        else:
            transformed = transformer(elem)

        if transformed is not None:
            new_elements.append(transformed)

    return PdPatch(patch.canvas, new_elements, patch.preamble)


def find_objects(patch: PdPatch, predicate: ElementPredicate) -> List[PdElement]:
    """Find all elements in a patch matching a predicate.

    Parameters
    ----------
    patch : PdPatch
        The patch to search
    predicate : callable
        A function that takes a PdElement and returns bool.
        See the ``ElementPredicate`` alias.

    Returns
    -------
    list of PdElement
        All matching elements
    """
    results: List[PdElement] = []
    for elem in patch.elements:
        if predicate(elem):
            results.append(elem)
        if isinstance(elem, PdSubpatch):
            # Recursively search subpatch
            results.extend(find_objects(PdPatch(elem.canvas, elem.elements), predicate))
    return results


def rename_sends_receives(patch: PdPatch, old_name: str, new_name: str) -> PdPatch:
    """Rename all send/receive symbols in a patch.

    Parameters
    ----------
    patch : PdPatch
        The patch to modify
    old_name : str
        The name to find
    new_name : str
        The replacement name

    Returns
    -------
    PdPatch
        A new patch with renamed symbols
    """

    _GUI_WITH_SEND_RECEIVE_LABEL = (
        PdSymbolAtom,
        PdBng,
        PdTgl,
        PdNbx,
        PdVsl,
        PdHsl,
        PdVradio,
        PdHradio,
        PdCnv,
    )

    def rename(elem: PdElement) -> Optional[PdElement]:
        if isinstance(elem, PdFloatAtom):
            return PdFloatAtom(
                elem.position,
                elem.width,
                elem.lower_limit,
                elem.upper_limit,
                elem.label_pos,
                new_name if elem.label == old_name else elem.label,
                new_name if elem.receive == old_name else elem.receive,
                new_name if elem.send == old_name else elem.send,
            )
        elif isinstance(elem, _GUI_WITH_SEND_RECEIVE_LABEL):
            return replace(
                elem,
                send=new_name if elem.send == old_name else elem.send,
                receive=new_name if elem.receive == old_name else elem.receive,
                label=new_name if elem.label == old_name else elem.label,
            )
        elif isinstance(elem, PdVu):
            return replace(
                elem,
                receive=new_name if elem.receive == old_name else elem.receive,
                label=new_name if elem.label == old_name else elem.label,
            )
        elif isinstance(elem, PdObj):
            # Check for send/receive objects
            if elem.class_name in (
                "send",
                "s",
                "receive",
                "r",
                "send~",
                "s~",
                "receive~",
                "r~",
            ):
                if elem.args and elem.args[0] == old_name:
                    return PdObj(elem.position, elem.class_name, (new_name,) + elem.args[1:])
        return elem

    return transform(patch, rename)
