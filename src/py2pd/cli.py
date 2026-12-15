"""Command-line interface: ``py2pd {validate,optimize,svg,rename} FILE``.

Commands that write a patch or an SVG print it to stdout unless ``-o`` names a
file. Diagnostics go to stderr. Exit status is 0 on success, 1 when
``validate`` finds a problem, and 2 for a usage, read or parse error.
"""

import argparse
from pathlib import Path
import sys
from typing import Iterator, List, Optional, Sequence, Tuple
import warnings

from .api import Patcher, Subpatch
from .ast import ParseError, parse_file, rename_sends_receives, serialize, to_builder
from .discover import discover_externals


def _load(path: str, args: argparse.Namespace) -> Patcher:
    """Read *path* into the builder, with discovered externals if asked for."""
    registry = None
    if args.path or args.discover:
        registry = discover_externals(args.path, include_defaults=args.discover)
    # validate_connections() reports what link() would warn about while reading.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return to_builder(parse_file(path), registry)


def _walk(patch: Patcher, label: str) -> Iterator[Tuple[str, Patcher]]:
    """Yield *patch* and every nested subpatch, each with a readable location."""
    yield label, patch
    for node in patch.nodes:
        if isinstance(node, Subpatch):
            yield from _walk(node.src, f"{label} > pd {node.parameters['name']}")


def _emit(text: str, out: Optional[str]) -> None:
    if out is None:
        sys.stdout.write(text)
    else:
        Path(out).write_text(text, encoding="utf-8", newline="\n")


def _validate(args: argparse.Namespace) -> int:
    failed = False
    for path in args.files:
        for label, patch in _walk(_load(path, args), path):
            for error in patch.validate_connections(check_cycles=False, raise_on_error=False):
                print(f"{label}: {error}")
                failed = True
    return 1 if failed else 0


def _optimize(args: argparse.Namespace) -> int:
    patch = _load(args.file, args)
    collapse = frozenset(name for name in args.collapse.split(",") if name)
    stats = patch.optimize(recursive=args.recursive, collapsible_objects=collapse)
    print(" ".join(f"{k}={v}" for k, v in stats.items()), file=sys.stderr)
    _emit(str(patch) + "\n", args.output)
    return 0


def _svg(args: argparse.Namespace) -> int:
    _emit(_load(args.file, args).to_svg(), args.output)
    return 0


def _rename(args: argparse.Namespace) -> int:
    patch = rename_sends_receives(parse_file(args.file), args.old, args.new)
    _emit(serialize(patch) + "\n", args.output)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="py2pd", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    registry = argparse.ArgumentParser(add_help=False)
    registry.add_argument(
        "--path",
        action="append",
        default=[],
        metavar="DIR",
        help="scan DIR for externals and abstractions to validate against (repeatable)",
    )
    registry.add_argument(
        "--discover",
        action="store_true",
        help="also scan the platform's default PureData search paths",
    )
    output = argparse.ArgumentParser(add_help=False)
    output.add_argument("-o", "--output", metavar="FILE", help="write here instead of stdout")

    cmd = commands.add_parser(
        "validate",
        parents=[registry],
        help="check connection indices and signal/control port types",
    )
    cmd.add_argument("files", nargs="+", metavar="FILE")
    cmd.set_defaults(run=_validate)

    cmd = commands.add_parser(
        "optimize", parents=[registry, output], help="remove unused objects and duplicate cords"
    )
    cmd.add_argument("file", metavar="FILE")
    cmd.add_argument("--recursive", action="store_true", help="optimize subpatches too")
    cmd.add_argument(
        "--collapse",
        default="",
        metavar="NAMES",
        help="comma-separated classes to bypass when they only pass a message through",
    )
    cmd.set_defaults(run=_optimize)

    cmd = commands.add_parser("svg", parents=[registry, output], help="render the patch as SVG")
    cmd.add_argument("file", metavar="FILE")
    cmd.set_defaults(run=_svg)

    cmd = commands.add_parser("rename", parents=[output], help="rename a send/receive symbol")
    cmd.add_argument("file", metavar="FILE")
    cmd.add_argument("old")
    cmd.add_argument("new")
    cmd.set_defaults(run=_rename, path=[], discover=False)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the CLI and return its exit status."""
    args = _parser().parse_args(argv)
    try:
        status: int = args.run(args)
    except (OSError, ParseError) as e:
        print(f"py2pd: {e}", file=sys.stderr)
        return 2
    return status


__all__: List[str] = ["main"]
