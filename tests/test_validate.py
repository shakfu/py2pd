"""Tests for py2pd.validate module.

Unit tests run without cypd.  Integration tests are skipped if cypd is
not installed.
"""

import sys
import threading
import time
import types

import pytest

from py2pd.api import Patcher
from py2pd.ast import CanvasProperties, PdPatch
from py2pd.integrations.cypd import (
    ValidationResult,
    _classify_messages,
    _PrintAccumulator,
    _serialize_input,
)

# =========================================================================
# Unit tests -- no cypd required
# =========================================================================


class TestPrintAccumulator:
    """Test _PrintAccumulator line-splitting logic."""

    def test_single_complete_line(self):
        acc = _PrintAccumulator()
        acc("hello world\n")
        assert acc.lines == ["hello world"]

    def test_fragments_to_line(self):
        acc = _PrintAccumulator()
        acc("hello")
        acc(" ")
        acc("world\n")
        assert acc.lines == ["hello world"]

    def test_multi_line(self):
        acc = _PrintAccumulator()
        acc("line1\nline2\n")
        assert acc.lines == ["line1", "line2"]

    def test_partial_then_complete(self):
        acc = _PrintAccumulator()
        acc("partial")
        assert acc.lines == []
        acc(" end\n")
        assert acc.lines == ["partial end"]

    def test_flush_partial(self):
        acc = _PrintAccumulator()
        acc("no newline")
        acc.flush()
        assert acc.lines == ["no newline"]

    def test_flush_empty(self):
        acc = _PrintAccumulator()
        acc.flush()
        assert acc.lines == []

    def test_flush_whitespace_only(self):
        acc = _PrintAccumulator()
        acc("   ")
        acc.flush()
        assert acc.lines == []

    def test_empty_lines_skipped(self):
        acc = _PrintAccumulator()
        acc("\n\n")
        assert acc.lines == []

    def test_mixed_fragments_and_newlines(self):
        acc = _PrintAccumulator()
        acc("a\nb")
        acc("c\nd\n")
        assert acc.lines == ["a", "bc", "d"]


class TestClassifyMessages:
    """Test _classify_messages error/warning detection."""

    def test_error_couldnt_create(self):
        lines = ["... couldn't create"]
        errors, warnings = _classify_messages(lines)
        assert len(errors) == 1
        assert len(warnings) == 0

    def test_error_no_such_object(self):
        lines = ["bogus_obj: no such object"]
        errors, warnings = _classify_messages(lines)
        assert len(errors) == 1

    def test_error_generic(self):
        lines = ["error: something went wrong"]
        errors, warnings = _classify_messages(lines)
        assert len(errors) == 1

    def test_warning_pattern(self):
        lines = ["warning: old syntax"]
        errors, warnings = _classify_messages(lines)
        assert len(errors) == 0
        assert len(warnings) == 1

    def test_deprecated_pattern(self):
        lines = ["deprecated feature used"]
        errors, warnings = _classify_messages(lines)
        assert len(errors) == 0
        assert len(warnings) == 1

    def test_clean_log(self):
        lines = ["print: hello", "some info"]
        errors, warnings = _classify_messages(lines)
        assert len(errors) == 0
        assert len(warnings) == 0

    def test_mixed(self):
        lines = [
            "print: ok",
            "error: bad thing",
            "warning: careful",
            "info line",
        ]
        errors, warnings = _classify_messages(lines)
        assert len(errors) == 1
        assert len(warnings) == 1

    def test_case_insensitive(self):
        lines = ["ERROR: caps", "Warning: mixed"]
        errors, warnings = _classify_messages(lines)
        assert len(errors) == 1
        assert len(warnings) == 1

    def test_empty(self):
        errors, warnings = _classify_messages([])
        assert errors == []
        assert warnings == []


class TestSerializePatch:
    """Test _serialize_input with different input types."""

    def test_patcher_input(self):
        p = Patcher()
        p.add("osc~ 440")
        result = _serialize_input(p)
        assert "#N canvas" in result
        assert "osc~ 440" in result

    def test_pdpatch_input(self):
        ast = PdPatch(canvas=CanvasProperties(), elements=[])
        result = _serialize_input(ast)
        assert "#N canvas" in result

    def test_invalid_type(self):
        with pytest.raises(TypeError, match="Expected Patcher or PdPatch"):
            _serialize_input("not a patch")

    def test_invalid_type_dict(self):
        with pytest.raises(TypeError):
            _serialize_input({"key": "value"})


class TestValidationResult:
    """Test ValidationResult dataclass."""

    def test_defaults(self):
        r = ValidationResult(ok=True)
        assert r.ok is True
        assert r.errors == []
        assert r.warnings == []
        assert r.log == []

    def test_with_errors(self):
        r = ValidationResult(
            ok=False,
            errors=["bad object"],
            warnings=["old syntax"],
            log=["line1", "line2"],
        )
        assert r.ok is False
        assert len(r.errors) == 1
        assert len(r.warnings) == 1
        assert len(r.log) == 2


class TestConcurrentFirstUse:
    """libpd is a process-wide singleton; its lazy init must run under the lock."""

    @staticmethod
    def _fake_cypd(calls, barrier):
        module = types.ModuleType("cypd")

        def init():
            calls.append("init")
            # Wait for every thread to arrive, so an unguarded check-then-set
            # cannot pass by luck of the scheduler.
            try:
                barrier.wait(timeout=0.5)
            except threading.BrokenBarrierError:
                pass
            time.sleep(0.05)

        def init_audio(in_channels, out_channels, sample_rate):
            calls.append("init_audio")

        module.init = init
        module.init_audio = init_audio
        module.set_print_callback = lambda cb: None
        module.clear_search_path = lambda: None
        module.add_to_search_path = lambda path: None
        module.open_patch = lambda name, directory: 1
        module.close_patch = lambda patch_id: None
        module.exists = lambda name: True
        module.dsp = lambda on=True: None
        return module

    def test_init_runs_once_under_concurrency(self, monkeypatch):
        import py2pd.integrations.cypd as mod

        threads_count = 4
        calls = []
        barrier = threading.Barrier(threads_count)

        monkeypatch.setitem(sys.modules, "cypd", self._fake_cypd(calls, barrier))
        monkeypatch.setattr(mod, "_libpd_initialized", False)

        p = Patcher()
        p.add("osc~ 440")

        results = []
        errors = []

        def run():
            try:
                results.append(
                    mod.validate_patch(p, include_default_paths=False, use_declare_paths=False)
                )
            except Exception as exc:  # pragma: no cover -- surfaces a real failure
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(threads_count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert errors == []
        assert len(results) == threads_count
        assert calls == ["init", "init_audio"]

    def test_init_is_not_retried_after_success(self, monkeypatch):
        import py2pd.integrations.cypd as mod

        calls = []
        monkeypatch.setitem(sys.modules, "cypd", self._fake_cypd(calls, threading.Barrier(1)))
        monkeypatch.setattr(mod, "_libpd_initialized", False)

        p = Patcher()
        p.add("osc~ 440")
        mod.validate_patch(p, include_default_paths=False, use_declare_paths=False)
        mod.validate_patch(p, include_default_paths=False, use_declare_paths=False)

        assert calls == ["init", "init_audio"]


class TestImportErrorWithoutCypd:
    """Test that validate_patch raises ImportError when cypd is missing."""

    def test_importerror_without_cypd(self, monkeypatch):
        import py2pd.integrations.cypd as mod

        # Reset the init flag so _ensure_libpd tries to import again
        monkeypatch.setattr(mod, "_libpd_initialized", False)

        import builtins

        real_import = builtins.__import__

        def mock_import(name, *args, **kwargs):
            if name == "cypd":
                raise ImportError("no cypd")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", mock_import)

        from py2pd.integrations.cypd import validate_patch

        p = Patcher()
        p.add("osc~ 440")
        with pytest.raises(ImportError, match="cypd is required"):
            validate_patch(p)


# =========================================================================
# Integration tests -- require cypd
# =========================================================================

_has_cypd = pytest.importorskip is not None  # just a truthy sentinel
try:
    import cypd as _cypd  # noqa: F401

    _has_cypd = True
except ImportError:
    _has_cypd = False

requires_cypd = pytest.mark.skipif(not _has_cypd, reason="cypd not installed")


@requires_cypd
class TestValidatePatchIntegration:
    """Integration tests that exercise real libpd loading."""

    def test_valid_patch(self):
        from py2pd.integrations.cypd import validate_patch

        p = Patcher()
        osc = p.add("osc~ 440")
        dac = p.add("dac~")
        p.link(osc, dac)
        p.link(osc, dac, inlet=1)
        result = validate_patch(p)
        assert result.ok is True
        assert result.errors == []

    def test_missing_external(self):
        from py2pd.integrations.cypd import validate_patch

        p = Patcher()
        p.add("__nonexistent_bogus_object_xyz__")
        result = validate_patch(p)
        assert result.ok is False
        assert any("__nonexistent_bogus_object_xyz__" in e for e in result.errors)

    def test_ast_input(self):
        from py2pd.ast import from_builder
        from py2pd.integrations.cypd import validate_patch

        p = Patcher()
        osc = p.add("osc~ 440")
        dac = p.add("dac~")
        p.link(osc, dac)
        ast = from_builder(p)
        result = validate_patch(ast)
        assert result.ok is True

    def test_check_receivers_found(self):
        from py2pd.integrations.cypd import validate_patch

        p = Patcher()
        p.add("r mytestreceiver")
        result = validate_patch(p, check_receivers=["mytestreceiver"])
        assert "receiver not found: mytestreceiver" not in result.errors

    def test_check_receivers_missing(self):
        from py2pd.integrations.cypd import validate_patch

        p = Patcher()
        p.add("osc~ 440")
        result = validate_patch(p, check_receivers=["__totally_missing_receiver__"])
        assert any("__totally_missing_receiver__" in e for e in result.errors)
        assert result.ok is False

    def test_search_paths(self, tmp_path):
        from py2pd.integrations.cypd import validate_patch

        abs_file = tmp_path / "myabs.pd"
        abs_file.write_text(
            "#N canvas 0 50 450 300 10;\n#X obj 10 10 inlet;\n#X obj 10 40 outlet;\n"
        )
        p = Patcher()
        p.add("myabs")
        result = validate_patch(
            p,
            search_paths=[str(tmp_path)],
            include_default_paths=False,
        )
        assert result.ok is True

    def _signal_into_control(self) -> Patcher:
        # Built past link(), which would refuse the cord.
        from py2pd.api import Connection

        p = Patcher()
        osc, out = p.add("osc~ 440"), p.add("print")
        p.connections.append(Connection(osc, 0, out, 0))
        return p

    def test_signal_into_control_inlet_is_an_error(self):
        from py2pd.integrations.cypd import validate_patch

        result = validate_patch(self._signal_into_control())
        assert result.ok is False
        assert any("nonsignal inlet" in e for e in result.errors)

    def test_loading_alone_does_not_see_it(self):
        from py2pd.integrations.cypd import validate_patch

        assert validate_patch(self._signal_into_control(), dsp=False).ok is True

    def test_dsp_is_off_afterwards(self):
        """A later validation must not inherit a running signal graph."""
        from py2pd.integrations.cypd import validate_patch

        validate_patch(self._signal_into_control())
        assert validate_patch(self._signal_into_control(), dsp=False).ok is True

    def test_log_populated(self):
        from py2pd.integrations.cypd import validate_patch

        p = Patcher()
        p.add("print hello")
        result = validate_patch(p)
        assert isinstance(result.log, list)


class TestCreateFailureContext:
    """PureData logs the failing object's text on the line before the error."""

    def test_object_name_is_attached_to_the_error(self):
        lines = ["verbose(0): __bogus_object__", "error: ... couldn't create"]
        errors, warnings = _classify_messages(lines)
        assert len(errors) == 1
        assert "__bogus_object__" in errors[0]

    def test_context_is_not_duplicated_when_already_present(self):
        lines = ["verbose(0): bogus", "bogus: couldn't create"]
        errors, _ = _classify_messages(lines)
        assert errors == ["bogus: couldn't create"]

    def test_context_only_applies_to_the_next_line(self):
        lines = ["verbose(0): foo", "all fine here", "error: ... couldn't create"]
        errors, _ = _classify_messages(lines)
        assert errors == ["error: ... couldn't create"]

    def test_verbose_lines_are_not_themselves_errors(self):
        errors, warnings = _classify_messages(["verbose(0): something"])
        assert errors == []
        assert warnings == []

    def test_unrelated_errors_are_untouched(self):
        errors, _ = _classify_messages(["error: something went wrong"])
        assert errors == ["error: something went wrong"]
