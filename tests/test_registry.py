"""Extra object registries, such as discover_externals() output, feeding validation."""

import pytest

from py2pd import (
    Patcher,
    PdConnectionError,
    discover_externals,
    lookup_object_io,
    parse,
    to_builder,
)
from py2pd.api import Subpatch

REGISTRY = {"mysynth": (2, 1), "osc~": (9, 9), "binary-ext": (None, None)}


class TestLookup:
    def test_extra_entry_is_used(self):
        assert lookup_object_io("mysynth 440", REGISTRY) == (2, 1)

    def test_builtin_wins_over_an_extra_entry(self):
        assert lookup_object_io("osc~", REGISTRY) == (2, 1)

    def test_rule_based_builtin_wins_too(self):
        assert lookup_object_io("dac~ 1 2 3", {"dac~": (1, 0)}) == (3, 0)


class TestPatcher:
    def test_add_takes_counts_from_the_registry(self):
        p = Patcher(registry=REGISTRY)
        node = p.add("mysynth 440")
        assert (node.num_inlets, node.num_outlets) == (2, 1)

    def test_link_is_validated_against_them(self):
        p = Patcher(registry=REGISTRY)
        synth = p.add("mysynth 440")
        with pytest.raises(PdConnectionError):
            p.link(p.add("metro 100"), synth, inlet=2)

    def test_add_abstraction_falls_back_to_the_registry(self):
        node = Patcher(registry=REGISTRY).add_abstraction("mysynth 440")
        assert (node.num_inlets, node.num_outlets) == (2, 1)

    def test_binary_external_stays_unknown(self):
        node = Patcher(registry=REGISTRY).add("binary-ext")
        assert (node.num_inlets, node.num_outlets) == (None, None)


class TestToBuilder:
    CONTENT = (
        "#N canvas 0 0 400 400 10;\n"
        "#X obj 10 10 mysynth;\n"
        "#N canvas 0 0 200 200 inner 0;\n"
        "#X obj 10 10 mysynth;\n"
        "#X restore 10 50 pd inner;\n"
    )

    def test_registry_reaches_nested_subpatches(self):
        patch = to_builder(parse(self.CONTENT), REGISTRY)
        sub = next(n for n in patch.nodes if isinstance(n, Subpatch))
        assert patch.nodes[0].num_inlets == 2
        assert sub.src.nodes[0].num_inlets == 2

    def test_discovered_abstraction_is_validated(self, tmp_path):
        (tmp_path / "mysynth.pd").write_text(
            "#N canvas 0 0 100 100 10;\n#X obj 10 10 inlet;\n#X obj 10 50 outlet~;\n"
        )
        registry = discover_externals([str(tmp_path)], include_defaults=False)
        patch = to_builder(parse(self.CONTENT), registry)
        assert (patch.nodes[0].num_inlets, patch.nodes[0].num_outlets) == (1, 1)
        errors = patch.validate_connections(check_cycles=False, raise_on_error=False)
        assert errors == []
