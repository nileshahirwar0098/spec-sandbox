import json
from pathlib import Path

from ledger import document

from spec_sandbox.cli import main

EXAMPLES = Path(__file__).parent.parent / "examples"


def test_the_example_spec_is_the_one_the_tests_use():
    assert json.loads((EXAMPLES / "ledger.json").read_text(encoding="utf-8")) == document()


def test_the_example_spec_passes_its_own_check(capsys):
    assert main(["check", str(EXAMPLES / "ledger.json"), "--strict"]) == 0
    assert "6 collections, 6 pass every step" in capsys.readouterr().out


def test_the_stripe_example_files_are_well_formed():
    hints = json.loads((EXAMPLES / "stripe.hints.json").read_text(encoding="utf-8"))
    seed = json.loads((EXAMPLES / "stripe.seed.json").read_text(encoding="utf-8"))
    assert set(hints) == {"order", "collections", "effects"}
    assert all(key.split(" ")[0] == "POST" and "set" in value for key, value in hints["effects"].items())
    assert all(isinstance(records, list) and path.startswith("/v1/") for path, records in seed.items())


def test_a_broken_hints_file_stops_the_command_line(tmp_path, capsys):
    hints = tmp_path / "hints.json"
    hints.write_text(json.dumps({"effects": {"POST /nowhere": {"set": {}}}}), encoding="utf-8")
    assert main(["plan", str(EXAMPLES / "ledger.json"), "--hints", str(hints)]) == 2
    assert capsys.readouterr().err == "spec-sandbox: effect hint for POST /nowhere: the spec has no such operation\n"
