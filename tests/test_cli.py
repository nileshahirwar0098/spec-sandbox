import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from ledger import document

from spec_sandbox.cli import main


@pytest.fixture
def spec_file(tmp_path):
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps(document()), encoding="utf-8")
    return str(path)


def test_plan_says_what_the_sandbox_would_do(spec_file, capsys):
    assert main(["plan", spec_file]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "Ledgerly 2.4: 27 operations"
    assert out[1] == "  stateful    23  create, read, change, delete and list on records the sandbox keeps"
    assert out[4] == "  refused      1  not served: the sandbox answers 501 and changes nothing"
    assert out[5] == "writes among the echo and canned operations: 1 (serve --strict answers them with 501)"
    assert out[6] == "sign-in the spec asks for: http bearer, key in header X-Api-Key, oauth2"
    assert out[7] == "collections: 6, of which 5 take writes"
    assert (
        "  /invoices  [create retrieve update list]  id in id  paging: cursor takes the token from the reply before; page size in page_size"
        in out
    )


def test_plan_can_list_every_operation(spec_file, capsys):
    main(["plan", spec_file, "--all"])
    out = capsys.readouterr().out
    assert "  refused  GET /invoices/{id}/pdf  (the response is not JSON)" in out
    assert "  stateful POST /customers\n" in out


def test_plan_as_json(spec_file, capsys):
    main(["plan", spec_file, "--json"])
    found = json.loads(capsys.readouterr().out)
    assert found["operations"] == {"stateful": 23, "echo": 1, "canned": 2, "refused": 1} and len(found["plan"]) == 27


def test_check_prints_what_passed_and_what_did_not_come_back(spec_file, capsys):
    assert main(["check", spec_file, "--strict"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("Ledgerly 2.4, replies checked with ")
    assert out[1] == "6 collections, 6 pass every step"
    assert out[2:7] == [
        "  create      5 of 5",
        "  retrieve    6 of 6",
        "  update      4 of 4",
        "  list        5 of 5",
        "  delete      3 of 3",
    ]
    assert out[-1] == "fields not read back as written: due (1)"


def test_check_strict_fails_when_a_collection_does_not_pass(tmp_path, capsys):
    doc = document()
    doc["components"]["schemas"]["Note"]["properties"]["text"]["pattern"] = "^never-matches$"
    path = tmp_path / "broken.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert main(["check", str(path)]) == 0
    assert main(["check", str(path), "--strict"]) == 1
    assert (
        "not passing:\n  /customers/{customer_id}/notes  create: reply does not fit its schema"
        in capsys.readouterr().out
    )


def test_image_writes_a_folder_docker_can_build(spec_file, tmp_path, capsys):
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({"/customers": [{"id": "acme", "name": "Acme"}]}), encoding="utf-8")
    out = tmp_path / "image"
    assert main(["image", spec_file, "--out", str(out), "--seed", str(seed), "--tag", "ledgerly-sandbox"]) == 0
    assert sorted(p.name for p in out.iterdir()) == [
        "Dockerfile",
        "hints.json",
        "seed.json",
        "spec.json",
        "spec_sandbox",
    ]
    assert json.loads((out / "spec.json").read_text(encoding="utf-8"))["info"]["title"] == "Ledgerly"
    assert (out / "spec_sandbox" / "app.py").exists() and not (out / "spec_sandbox" / "__pycache__").exists()
    printed = capsys.readouterr().out
    assert "docker build -t ledgerly-sandbox" in printed
    assert "docker run --rm -p 127.0.0.1:4010:4010 ledgerly-sandbox" in printed
    assert '"--state", "/data/state.json"' in (out / "Dockerfile").read_text(encoding="utf-8")


def test_a_seed_that_does_not_fit_stops_the_image_before_it_is_built(spec_file, tmp_path, capsys):
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({"/nowhere": [{}]}), encoding="utf-8")
    assert main(["image", spec_file, "--out", str(tmp_path / "image"), "--seed", str(seed)]) == 2
    assert capsys.readouterr().err == "spec-sandbox: no collection at /nowhere\n"


def test_a_file_that_is_not_a_spec_is_reported_plainly(tmp_path, capsys):
    path = tmp_path / "old.json"
    path.write_text(json.dumps({"swagger": "2.0", "paths": {}}), encoding="utf-8")
    assert main(["plan", str(path)]) == 2
    assert capsys.readouterr().err == "spec-sandbox: OpenAPI 3 is needed and this document says swagger 2.0\n"
    assert main(["plan", str(tmp_path / "missing.json")]) == 2


def test_a_reader_that_stops_early_gets_no_complaint(tmp_path):
    reply = {"200": {"description": "ok"}}
    paths = {f"/things{n}/report": {"get": {"responses": reply}} for n in range(4000)}
    big = tmp_path / "big.json"
    big.write_text(json.dumps({"openapi": "3.0.0", "info": {"title": "Big", "version": "1"}, "paths": paths}))
    src = str(Path(__file__).resolve().parent.parent / "src")
    run = subprocess.Popen(
        [sys.executable, "-m", "spec_sandbox", "plan", str(big), "--all"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": src},
    )
    assert run.stdout.read(8) == b"Big 1: 4"
    run.stdout.close()  # what `| head -1` does
    complaint = run.stderr.read()
    run.stderr.close()
    assert (run.wait(timeout=60), complaint) == (0, b"")
