"""Signal and control port types: the table, the link-time check, and PureData's
own verdict on that table."""

import pytest

from py2pd import Patcher, PdConnectionError
from py2pd.api import (
    _SIGNAL_PORTS,
    PD_OBJECT_REGISTRY,
    Connection,
    PdConnectionWarning,
    lookup_object_io,
    lookup_signal_ports,
)
from tests.pd_runner import PD_BIN, SKIP_REASON, run_in_pd

PD_DSP_ERROR = "audio signal outlet connected to nonsignal inlet"

# Every registry class bare, plus the forms whose ports depend on arguments.
PROBED = [
    *PD_OBJECT_REGISTRY,
    *("+~ 1", "-~ 1", "*~ 1", "/~ 1"),
    *("dac~", "dac~ 1 2 3", "adc~", "adc~ 1 2 3", "t b f", "pack f f", "route a b"),
]


class TestLookup:
    def test_binop_argument_makes_the_right_inlet_control(self):
        assert lookup_signal_ports("*~") == ({0, 1}, {0})
        assert lookup_signal_ports("*~ 0.5") == ({0}, {0})

    def test_channel_count_follows_arguments(self):
        assert lookup_signal_ports("dac~ 1 2 3 4") == ({0, 1, 2, 3}, frozenset())
        assert lookup_signal_ports("adc~") == (frozenset(), {0, 1})

    def test_control_classes_have_no_signal_ports(self):
        assert lookup_signal_ports("metro 100") == (frozenset(), frozenset())
        assert lookup_signal_ports("t b b") == (frozenset(), frozenset())

    def test_unknown_class_is_unknown(self):
        assert lookup_signal_ports("some-external~") == (None, None)
        assert lookup_signal_ports("") == (None, None)

    def test_every_table_entry_is_a_registry_class(self):
        assert set(_SIGNAL_PORTS) <= set(PD_OBJECT_REGISTRY)


class TestLinkCheck:
    def test_signal_into_control_inlet_raises(self):
        p = Patcher()
        osc = p.add("osc~ 440")
        with pytest.raises(PdConnectionError, match="control only"):
            p.link(osc, p.add("print"))

    def test_signal_into_control_inlet_of_a_signal_object_raises(self):
        p = Patcher()
        osc = p.add("osc~ 440")
        with pytest.raises(PdConnectionError):
            p.link(osc, p.add("osc~"), inlet=1)  # phase reset takes a float

    def test_signal_into_gui_raises(self):
        p = Patcher()
        osc = p.add("osc~ 440")
        with pytest.raises(PdConnectionError):
            p.link(osc, p.add_hslider())

    def test_control_into_signal_inlet_is_fine(self):
        p = Patcher()
        p.link(p.add("metro 100"), p.add("osc~"))

    def test_unknown_side_is_not_checked(self):
        p = Patcher()
        p.link(p.add("osc~ 440"), p.add("some-external"))

    def test_warns_when_not_validating(self):
        p = Patcher(validate_links=False)
        osc = p.add("osc~ 440")
        with pytest.warns(PdConnectionWarning, match="control only"):
            p.link(osc, p.add("print"))

    def test_validate_reports_it(self):
        p = Patcher()
        osc, out = p.add("osc~ 440"), p.add("print")
        p.connections.append(Connection(osc, 0, out, 0))
        errors = p.validate_connections(check_cycles=False, raise_on_error=False)
        assert len(errors) == 1 and "control only" in errors[0]

    def test_out_of_range_inlet_is_reported_once(self):
        p = Patcher(validate_links=False)
        osc = p.add("osc~ 440")
        dac = p.add("dac~")
        with pytest.warns(PdConnectionWarning) as record:
            p.link(osc, dac, inlet=9)
        assert len(record) == 1


class TestSubpatchPorts:
    def test_inferred_from_inner_inlet_and_outlet_objects(self):
        inner = Patcher()
        inner.add("inlet~")
        inner.add("inlet")
        inner.add("outlet~")
        sp = Patcher().add_subpatch("s", inner)
        assert (sp.signal_inlets, sp.signal_outlets) == ({0}, {0})

    def test_signal_into_control_inlet_of_a_subpatch_raises(self):
        inner = Patcher()
        inner.add("inlet~")
        inner.add("inlet")
        p = Patcher()
        sp = p.add_subpatch("s", inner)
        osc = p.add("osc~ 440")
        p.link(osc, sp, inlet=0)
        with pytest.raises(PdConnectionError):
            p.link(osc, sp, inlet=1)

    def test_unknown_when_counts_are_given(self):
        inner = Patcher()
        inner.add("inlet~")
        sp = Patcher().add_subpatch("s", inner, num_inlets=1, num_outlets=0)
        assert sp.signal_inlets is None


class TestAbstractionPorts:
    ABSTRACTION = (
        "#N canvas 0 0 200 200 10;\n"
        "#X obj 100 10 inlet;\n"
        "#X obj 10 10 inlet~;\n"  # leftmost, so the parent's inlet 0
        "#X obj 10 90 outlet~;\n"
        "#N canvas 0 0 100 100 inner 0;\n"
        "#X obj 10 10 inlet~;\n"  # belongs to the subpatch, not the abstraction
        "#X restore 10 50 pd inner;\n"
    )

    @pytest.fixture
    def path(self, tmp_path):
        path = tmp_path / "abs.pd"
        path.write_text(self.ABSTRACTION)
        return str(path)

    def test_inferred_from_the_file_in_x_order(self, path):
        node = Patcher().add_abstraction("abs", source_path=path)
        assert (node.num_inlets, node.num_outlets) == (2, 1)
        assert (node.signal_inlets, node.signal_outlets) == ({0}, {0})

    def test_add_with_source_path_too(self, path):
        node = Patcher().add("abs", source_path=path)
        assert (node.signal_inlets, node.signal_outlets) == ({0}, {0})

    def test_signal_into_its_control_inlet_raises(self, path):
        p = Patcher()
        node = p.add_abstraction("abs", source_path=path)
        osc = p.add("osc~ 440")
        p.link(osc, node, inlet=0)
        with pytest.raises(PdConnectionError):
            p.link(osc, node, inlet=1)

    def test_unknown_when_counts_are_given(self, path):
        node = Patcher().add_abstraction("abs", source_path=path, num_inlets=2)
        assert node.signal_inlets is None

    def test_unknown_from_a_counts_only_registry(self):
        node = Patcher(registry={"abs": (2, 1)}).add_abstraction("abs")
        assert node.num_inlets == 2 and node.signal_inlets is None


def _probe_patch(valid: bool) -> tuple[Patcher, int]:
    """One patch exercising every port of every probed class.

    With *valid*, it holds only cords the table says PureData accepts: [sig~]
    into each signal inlet, each control outlet into [print]. Otherwise only
    cords it says PureData drops: [sig~] into each control inlet, each signal
    outlet into [print]. Returns the patch and its cord count.
    """
    p = Patcher(validate_links=False)
    cords = 0
    for text in PROBED:
        n_in, n_out = lookup_object_io(text)
        sig_in, sig_out = lookup_signal_ports(text)
        assert sig_in is not None and sig_out is not None
        if n_in is None or n_out is None:
            continue  # [pipe]: arity follows its arguments and is not tabled
        node = p.add(text)
        for i in range(n_in):
            if (i in sig_in) == valid:
                p.connections.append(Connection(p.add("sig~ 1"), 0, node, i))
                cords += 1
        for j in range(n_out):
            if (j in sig_out) != valid:
                p.connections.append(Connection(node, j, p.add("print"), 0))
                cords += 1
    return p, cords


@pytest.mark.skipif(PD_BIN is None, reason=SKIP_REASON)
class TestTableMatchesPureData:
    """PureData's console names no object, so each claim is pinned by count."""

    def test_cords_claimed_valid_are_accepted(self, tmp_path):
        p, _ = _probe_patch(valid=True)
        p.save(tmp_path / "valid.pd")
        assert PD_DSP_ERROR not in run_in_pd(str(tmp_path / "valid.pd"), dsp=True)

    def test_cords_claimed_invalid_are_each_rejected(self, tmp_path):
        p, cords = _probe_patch(valid=False)
        p.save(tmp_path / "invalid.pd")
        output = run_in_pd(str(tmp_path / "invalid.pd"), dsp=True)
        assert output.count(PD_DSP_ERROR) == cords
