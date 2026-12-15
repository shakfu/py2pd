"""Editing a patch: remove, unlink, replace and find, and the index bookkeeping
they depend on."""

import pytest

from py2pd import NodeNotFoundError, Patcher, PdConnectionError, parse, to_builder
from py2pd.api import Connection, Obj, PdConnectionWarning

DECLARED = (
    "#N canvas 0 0 400 400 10;\n"
    "#X declare -path foo;\n"
    "#X obj 10 10 osc~ 440;\n"
    "#X obj 10 50 dac~;\n"
    "#X connect 0 0 1 0;\n"
)


def chain() -> tuple[Patcher, Obj, Obj, Obj]:
    p = Patcher()
    osc = p.add("osc~ 440")
    gain = p.add("*~ 0.5")
    dac = p.add("dac~")
    p.link(osc, gain)
    p.link(gain, dac)
    p.link(gain, dac, inlet=1)
    return p, osc, gain, dac


class TestRemove:
    def test_drops_the_node_and_its_connections(self):
        p, osc, gain, dac = chain()
        p.remove(gain)
        assert p.nodes == [osc, dac]
        assert p.connections == []

    def test_later_indices_are_renumbered_on_write(self):
        p, osc, gain, dac = chain()
        p.link(osc, dac)
        p.remove(gain)
        assert str(p).endswith("#X connect 0 0 1 0;")

    def test_missing_node_raises(self):
        p, *_ = chain()
        with pytest.raises(NodeNotFoundError):
            p.remove(Obj(0, 0, "osc~"))


class TestUnlink:
    def test_removes_only_the_named_cord(self):
        p, osc, gain, dac = chain()
        p.unlink(gain, dac, inlet=1)
        assert p.connections == [Connection(osc, 0, gain, 0), Connection(gain, 0, dac, 0)]

    def test_accepts_outlet_syntax(self):
        p, osc, gain, _ = chain()
        p.unlink(osc[0], gain)
        assert Connection(osc, 0, gain, 0) not in p.connections

    def test_removes_duplicates_with_it(self):
        p, osc, gain, _ = chain()
        p.link(osc, gain)
        p.unlink(osc, gain)
        assert Connection(osc, 0, gain, 0) not in p.connections

    def test_absent_cord_raises(self):
        p, osc, _, dac = chain()
        with pytest.raises(PdConnectionError):
            p.unlink(osc, dac)


class TestReplace:
    def test_keeps_place_position_and_cords(self):
        p, osc, gain, dac = chain()
        before = str(p)
        new = p.replace(osc, "phasor~ 440")
        assert p.nodes[0] is new
        assert new.position == osc.position
        assert Connection(new, 0, gain, 0) in p.connections
        assert str(p) == before.replace("osc~ 440", "phasor~ 440")

    def test_new_node_takes_the_layout_anchor(self):
        p, _, _, dac = chain()
        new = p.replace(dac, "dac~ 1 2")
        assert p.layout.row_head is new

    def test_cord_that_no_longer_fits_raises_and_changes_nothing(self):
        p, osc, gain, dac = chain()
        before = (list(p.nodes), list(p.connections))
        with pytest.raises(PdConnectionError):
            p.replace(dac, "dac~ 1")  # one inlet; inlet 1 is connected
        assert (p.nodes, p.connections) == before

    def test_cord_that_no_longer_fits_warns_when_not_validating(self):
        p = Patcher(validate_links=False)
        osc = p.add("osc~ 440")
        dac = p.add("dac~")
        p.link(osc, dac, inlet=1)
        with pytest.warns(PdConnectionWarning):
            p.replace(dac, "dac~ 1")

    def test_signal_into_control_inlet_raises(self):
        p, osc, gain, _ = chain()
        with pytest.raises(PdConnectionError, match="control only"):
            p.replace(gain, "print")


class TestFind:
    def test_by_class_name(self):
        p, osc, _, _ = chain()
        assert p.find("osc~") == [osc]

    def test_by_predicate(self):
        p, _, gain, dac = chain()
        assert p.find(lambda n: n.num_outlets == 0) == [dac]
        assert p.find(lambda n: "0.5" in n.parameters.get("text", "")) == [gain]


class TestStatementsAreNotEndpoints:
    def test_linking_a_declare_raises(self):
        p = to_builder(parse(DECLARED))
        declare, osc = p.nodes[0], p.nodes[1]
        with pytest.raises(PdConnectionError, match="not an object"):
            p.link(osc, declare)


class TestDeclareShiftsNothing:
    """A #X declare occupies a node-list position but no #X connect index.

    Connections once stored the connect index, and the graph passes read it as
    a list position, so in a parsed patch with a declare they saw the wrong
    nodes.
    """

    def test_optimize_keeps_the_connected_nodes(self):
        p = to_builder(parse(DECLARED))
        result = p.optimize()
        assert result["nodes_removed"] == 0
        assert str(p).strip() == DECLARED.strip()

    def test_optimize_keeps_the_declare(self):
        p = to_builder(parse(DECLARED))
        p.remove(p.nodes[2])  # dac~, leaving osc~ unconnected
        p.optimize()
        assert "#X declare -path foo;" in str(p)

    def test_cycle_positions_are_list_positions(self):
        p = to_builder(parse(DECLARED))
        osc, dac = p.nodes[1], p.nodes[2]
        p.connections.append(Connection(dac, 0, osc, 0))
        assert p.detect_cycles() == [[1, 2, 1]]

    def test_edits_after_reading_write_correct_indices(self):
        p = to_builder(parse(DECLARED))
        osc = p.nodes[1]
        gain = p.add("*~ 0.5")
        p.link(osc, gain)
        assert str(p).endswith("#X connect 0 0 1 0;\n#X connect 0 0 2 0;")


class TestDanglingConnection:
    def test_write_raises_rather_than_misnumbering(self):
        p, osc, gain, dac = chain()
        p.nodes.remove(gain)  # bypasses remove(), leaving its cords behind
        with pytest.raises(NodeNotFoundError):
            str(p)

    def test_validate_reports_it(self):
        p, osc, gain, dac = chain()
        p.nodes.remove(gain)
        errors = p.validate_connections(check_cycles=False, raise_on_error=False)
        assert errors and all("not found in patch" in e for e in errors)
