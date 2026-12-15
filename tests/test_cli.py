"""The py2pd command line."""

import subprocess
import sys

import pytest

from py2pd import parse_file
from py2pd.cli import main

CLEAN = (
    "#N canvas 0 0 400 400 10;\n"
    "#X declare -path foo;\n"
    "#X obj 10 10 osc~ 440;\n"
    "#X obj 10 50 abs;\n"
    "#X obj 10 90 dac~;\n"
    "#X obj 10 130 r tick;\n"
    "#X connect 0 0 2 0;\n"
    "#X connect 0 0 2 0;\n"
)

BROKEN = (
    "#N canvas 0 0 400 400 10;\n"
    "#X obj 10 10 osc~ 440;\n"
    "#X obj 10 50 print;\n"
    "#N canvas 0 0 200 200 inner 0;\n"
    "#X obj 10 10 osc~;\n"
    "#X obj 10 50 dac~;\n"
    "#X connect 0 0 1 5;\n"
    "#X restore 10 90 pd inner;\n"
    "#X connect 0 0 1 0;\n"
)


@pytest.fixture
def clean(tmp_path):
    path = tmp_path / "clean.pd"
    path.write_text(CLEAN)
    return path


@pytest.fixture
def broken(tmp_path):
    path = tmp_path / "broken.pd"
    path.write_text(BROKEN)
    return path


class TestValidate:
    def test_clean_patch_exits_zero(self, clean, capsys):
        assert main(["validate", str(clean)]) == 0
        assert capsys.readouterr().out == ""

    def test_reports_each_problem_with_its_location(self, broken, capsys):
        assert main(["validate", str(broken)]) == 1
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 2
        assert lines[0].startswith(f"{broken}: ") and "control only" in lines[0]
        assert lines[1].startswith(f"{broken} > pd inner: ") and "inlet index 5" in lines[1]

    def test_path_supplies_abstraction_counts(self, tmp_path, capsys):
        lib = tmp_path / "lib"
        lib.mkdir()
        (lib / "one.pd").write_text("#N canvas 0 0 100 100 10;\n#X obj 10 10 inlet;\n")
        patch = tmp_path / "uses.pd"
        patch.write_text(
            "#N canvas 0 0 400 400 10;\n#X obj 10 10 metro 100;\n#X obj 10 50 one;\n"
            "#X connect 0 0 1 1;\n"
        )
        assert main(["validate", str(patch)]) == 0
        assert main(["validate", "--path", str(lib), str(patch)]) == 1
        assert "inlet index 1" in capsys.readouterr().out

    def test_missing_file_exits_two(self, tmp_path, capsys):
        assert main(["validate", str(tmp_path / "nope.pd")]) == 2
        assert "nope.pd" in capsys.readouterr().err


class TestOptimize:
    def test_writes_the_optimized_patch(self, clean, tmp_path, capsys):
        out = tmp_path / "out.pd"
        assert main(["optimize", str(clean), "-o", str(out)]) == 0
        text = out.read_text()
        assert "abs" not in text
        assert "#X declare -path foo;" in text
        assert text.count("#X connect") == 1
        assert "nodes_removed=2" in capsys.readouterr().err  # abs, and the idle [r tick]

    def test_stdout_by_default(self, clean, capsys):
        main(["optimize", str(clean)])
        assert capsys.readouterr().out.startswith("#N canvas")


class TestSvg:
    def test_writes_svg(self, clean, capsys):
        assert main(["svg", str(clean)]) == 0
        assert capsys.readouterr().out.startswith("<svg")


class TestRename:
    def test_renames_and_preserves_the_rest(self, clean, tmp_path):
        out = tmp_path / "out.pd"
        assert main(["rename", str(clean), "tick", "tock", "-o", str(out)]) == 0
        assert out.read_text() == CLEAN.replace("r tick", "r tock")
        parse_file(str(out))


def test_runs_as_a_module(clean):
    proc = subprocess.run(
        [sys.executable, "-m", "py2pd", "validate", str(clean)], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
