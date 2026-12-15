"""Patch validation via libpd (cypd).

Loads a patch into libpd and captures print output to detect errors
(missing objects, unresolved externals, etc.). Requires the optional
``cypd`` package -- raises ``ImportError`` if not installed.

Usage::

    from py2pd import validate_patch, Patcher
    p = Patcher()
    osc = p.add('osc~ 440')
    dac = p.add('dac~')
    p.link(osc, dac)
    result = validate_patch(p)
    assert result.ok
"""

from dataclasses import dataclass, field
import os
import re
import tempfile
import threading
from typing import Any, Optional, Sequence

from ..api import Patcher
from ..ast import PdPatch, parse, serialize

# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass
class ValidationResult:
    """Result of validating a PureData patch via libpd."""

    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    log: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Print accumulator -- libpd delivers fragments, we need complete lines
# ---------------------------------------------------------------------------


class _PrintAccumulator:
    """Collects libpd print fragments and splits them into complete lines.

    libpd's print hook delivers output as word-level fragments (e.g.
    ``"hello"``, ``" "``, ``"world\\n"``).  This callable buffers fragments
    and produces finished lines on each ``\\n``.
    """

    def __init__(self) -> None:
        self._buffer: str = ""
        self.lines: list[str] = []

    def __call__(self, fragment: str) -> None:
        self._buffer += fragment
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            if line:
                self.lines.append(line)

    def flush(self) -> None:
        """Flush any remaining partial line."""
        if self._buffer.strip():
            self.lines.append(self._buffer.strip())
        self._buffer = ""


# ---------------------------------------------------------------------------
# Message classification
# ---------------------------------------------------------------------------

_ERROR_PATTERNS = ("couldn't create", "no such object", "error:")
_WARNING_PATTERNS = ("warning:", "deprecated")

# PureData reports a failed object on two lines: the object's text on a
# "verbose(0):" line, then a generic "error: ... couldn't create". Taken alone
# the error names nothing, which is useless for telling the caller what to fix.
_CONTEXT_LINE = re.compile(r"^verbose\(\d+\):\s*(.+)$")
_CREATE_FAILURE = re.compile(r"couldn't create", re.IGNORECASE)


def _classify_messages(lines: list[str]) -> tuple[list[str], list[str]]:
    """Classify accumulated libpd lines into errors and warnings.

    A "couldn't create" error is annotated with the object text PureData logged
    just before it, so the caller learns which object failed rather than only
    that something did.

    Returns (errors, warnings).
    """
    errors: list[str] = []
    warnings: list[str] = []
    context: Optional[str] = None

    for line in lines:
        match = _CONTEXT_LINE.match(line)
        if match:
            context = match.group(1).strip()
            continue

        lower = line.lower()
        if any(pat in lower for pat in _ERROR_PATTERNS):
            if context and _CREATE_FAILURE.search(line) and context not in line:
                errors.append(f"{line} [{context}]")
            else:
                errors.append(line)
        elif any(pat in lower for pat in _WARNING_PATTERNS):
            warnings.append(line)
        context = None

    return errors, warnings


# ---------------------------------------------------------------------------
# libpd lazy init
# ---------------------------------------------------------------------------

_libpd_initialized = False

# libpd is a single global instance: one search path list, one print callback.
# Serialize access so two threads cannot interleave their patches or capture
# each other's console output.
_libpd_lock = threading.Lock()


def _ensure_libpd() -> None:
    """Lazy-initialize libpd exactly once.  Raises ImportError if cypd is missing."""
    global _libpd_initialized
    if _libpd_initialized:
        return

    try:
        import cypd  # noqa: F401
    except ImportError:
        raise ImportError(
            "cypd is required for patch validation but is not installed. "
            "Install it with: pip install cypd"
        ) from None

    cypd.init()
    cypd.init_audio(1, 2, 44100)
    _libpd_initialized = True


# ---------------------------------------------------------------------------
# Serialization helper
# ---------------------------------------------------------------------------


def _serialize_input(patch: "Patcher | PdPatch") -> str:
    """Serialize a Patcher or PdPatch to .pd file content."""
    if isinstance(patch, Patcher):
        return str(patch)
    if isinstance(patch, PdPatch):
        return serialize(patch)
    raise TypeError(f"Expected Patcher or PdPatch, got {type(patch).__name__}")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def validate_patch(
    patch: "Patcher | PdPatch",
    *,
    search_paths: Optional[Sequence[str]] = None,
    include_default_paths: bool = True,
    use_declare_paths: bool = True,
    check_receivers: Optional[Sequence[str]] = None,
    work_dir: Optional[str] = None,
    dsp: bool = True,
) -> ValidationResult:
    """Validate a PureData patch by loading it in libpd.

    Serializes the patch to a temporary file, configures search paths,
    loads the patch via cypd, and captures libpd print output to detect
    errors (missing objects, unresolved externals, etc.).

    Parameters
    ----------
    patch : Patcher or PdPatch
        The patch to validate.
    search_paths : sequence of str, optional
        Additional directories to add to libpd's search path.
    include_default_paths : bool
        Whether to include platform-default PureData search paths
        (default ``True``).
    use_declare_paths : bool
        Whether to extract and add ``#X declare -path`` entries from the
        patch (default ``True``).
    check_receivers : sequence of str, optional
        Receiver names to verify exist after loading the patch.
    work_dir : str, optional
        Directory to write the temporary patch into. Defaults to the system
        temp directory, where a patch's sibling abstractions will not resolve --
        pass the directory the patch belongs to when it references neighbouring
        ``.pd`` files, or validation will report them as missing objects.
    dsp : bool
        Switch DSP on after loading (default ``True``). PureData reports a
        signal outlet wired to a control-only inlet, and a DSP loop, only when
        it builds the signal graph; loading alone is silent about both.

    Notes
    -----
    libpd is a process-wide singleton, so calls are serialized internally and
    the search path is reset afterwards. Do not rely on search paths configured
    outside this function surviving a call.

    Returns
    -------
    ValidationResult
        Contains ``ok`` (bool), ``errors``, ``warnings``, and ``log``.

    Raises
    ------
    ImportError
        If ``cypd`` is not installed.
    TypeError
        If *patch* is not a ``Patcher`` or ``PdPatch``.
    """
    content = _serialize_input(patch)

    with _libpd_lock:
        _ensure_libpd()

        import cypd

        return _validate_locked(
            cypd,
            content,
            search_paths=search_paths,
            include_default_paths=include_default_paths,
            use_declare_paths=use_declare_paths,
            check_receivers=check_receivers,
            work_dir=work_dir,
            dsp=dsp,
        )


def _validate_locked(
    cypd: Any,
    content: str,
    *,
    search_paths: Optional[Sequence[str]],
    include_default_paths: bool,
    use_declare_paths: bool,
    check_receivers: Optional[Sequence[str]],
    work_dir: Optional[str],
    dsp: bool,
) -> ValidationResult:
    """Body of :func:`validate_patch`, run while holding the libpd lock."""

    # Set up print accumulator
    acc = _PrintAccumulator()
    cypd.set_print_callback(acc)

    # Configure search paths
    cypd.clear_search_path()
    if search_paths:
        for p in search_paths:
            cypd.add_to_search_path(p)
    if include_default_paths:
        from ..discover import default_search_paths

        for p in default_search_paths():
            cypd.add_to_search_path(p)
    if use_declare_paths:
        try:
            ast = parse(content)
            from ..discover import extract_declare_paths

            for p in extract_declare_paths(ast):
                cypd.add_to_search_path(p)
        except Exception:
            pass  # non-fatal: declare extraction is best-effort

    # Write to temp file and load
    tmp_path: Optional[str] = None
    patch_id = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".pd", delete=False, dir=work_dir, encoding="utf-8"
        ) as tmp:
            tmp.write(content)
            tmp_path = tmp.name

        tmp_dir = os.path.dirname(tmp_path)
        tmp_name = os.path.basename(tmp_path)
        patch_id = cypd.open_patch(tmp_name, tmp_dir)
        if dsp:
            cypd.dsp(True)  # builds the signal graph, which reports what loading does not

        # Flush any remaining print fragments
        acc.flush()

        # Classify messages
        errors, warnings = _classify_messages(acc.lines)

        # Check receivers if requested
        if check_receivers:
            for name in check_receivers:
                if not cypd.exists(name):
                    errors.append(f"receiver not found: {name}")

        return ValidationResult(
            ok=len(errors) == 0,
            errors=errors,
            warnings=warnings,
            log=list(acc.lines),
        )

    except IOError as exc:
        acc.flush()
        errors, warnings = _classify_messages(acc.lines)
        errors.append(f"failed to open patch: {exc}")
        return ValidationResult(
            ok=False,
            errors=errors,
            warnings=warnings,
            log=list(acc.lines),
        )
    finally:
        if dsp:
            cypd.dsp(False)
        if patch_id is not None:
            try:
                cypd.close_patch(patch_id)
            except Exception:
                pass
        cypd.clear_search_path()
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
