import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

from ppno import cli

ROOT = Path(__file__).resolve().parents[1]


def engine(*args, cwd=None, **kwargs):
    return subprocess.run([sys.executable, "-m", "ppno.cli", *map(str, args)], capture_output=True,
                          text=True, encoding="utf-8", cwd=cwd, timeout=600, **kwargs)


def strict_load(path):
    def reject(value):
        raise ValueError(f"non-standard number {value}")
    return json.loads(Path(path).read_text(encoding="utf-8"), parse_constant=reject)


def test_validate_valid_project(small_project, tmp_path):
    out = tmp_path / "out dir" / "validation.json"
    assert cli.main(["validate", str(small_project), "--output", str(out)]) == cli.EXIT_OK
    doc = strict_load(out)
    assert doc["contract"] == "ppno.validation" and doc["status"] == "valid"
    assert doc["contract_version"] == cli.CONTRACT_VERSION and doc["engine_version"]
    assert set(doc["inputs"]) == {"project", "catalog", "inp"}
    assert all(len(item["sha256"]) == 64 for item in doc["inputs"].values())
    assert doc["summary"]["pipes"] == 3 and isinstance(doc["summary"]["min_cost"], float)
    assert doc["issues"] == []


def test_validate_invalid_project_reports_locations(small_project, tmp_path):
    text = small_project.read_text(encoding="utf-8")
    small_project.write_text(text.replace("3 A", "999 A"), encoding="utf-8")
    out = tmp_path / "v.json"
    assert cli.main(["validate", str(small_project), "--output", str(out)]) == cli.EXIT_INVALID
    doc = strict_load(out)
    assert doc["status"] == "invalid"
    issue = doc["issues"][0]
    assert issue == {"severity": "error", "code": "pipe_not_found", "file": str(small_project.resolve()),
                     "section": "PIPES", "line": 13, "entity": "999",
                     "message": "Pipe '999' not found in the EPANET model"}


@pytest.mark.parametrize("target", ["project", "catalog", "inp"])
def test_changed_input_invalidates_previous_validation(small_project, tmp_path, target):
    validation = tmp_path / "v.json"
    assert cli.main(["validate", str(small_project), "--output", str(validation)]) == 0
    files = {"project": small_project, "catalog": small_project.parent / "pipes.pnc",
             "inp": small_project.parent / "HAN.inp"}
    with files[target].open("a", encoding="utf-8") as handle:
        handle.write("\n; edited\n")
    results = tmp_path / "r.json"
    code = cli.main(["solve", str(small_project), "--validation", str(validation), "--output", str(results)])
    assert code == cli.EXIT_INVALID
    doc = strict_load(results)
    assert doc["status"] == "invalid" and doc["solution"] is None
    assert any(d["code"] == "validation_mismatch" and target in d["message"] for d in doc["diagnostics"])


def test_changed_configuration_invalidates_validation(small_project, tmp_path):
    validation = tmp_path / "v.json"
    cli.main(["validate", str(small_project), "--output", str(validation)])
    code = cli.main(["solve", str(small_project), "--validation", str(validation), "--seed", "4",
                     "--output", str(tmp_path / "r.json")])
    assert code == cli.EXIT_INVALID


def test_solve_subprocess_events_and_results(examples, tmp_path):
    validation = tmp_path / "runs" / "001" / "validation.json"
    results = tmp_path / "runs" / "001" / "results.json"
    project = examples / "example_1.pno"
    options = ["--seed", 5, "--retries", "1", "--max-time", "3"]
    done = engine("validate", project, "--output", validation, *options, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert done.stdout == ""  # logs only on stderr
    done = engine("solve", project, "--validation", validation, "--output", results,
                  "--progress", "jsonl", *options, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    events = [json.loads(line) for line in done.stdout.splitlines()]
    assert events[0]["type"] == "started" and events[-1]["type"] == "finished"
    assert {"stage_started", "progress", "improvement"} <= {e["type"] for e in events}
    assert len({e["run_id"] for e in events}) == 1
    assert all(e["contract_version"] == cli.CONTRACT_VERSION for e in events)
    doc = strict_load(results)
    assert doc["run_id"] == events[0]["run_id"]
    assert doc["status"] == "success" and doc["exit_code"] == 0
    assert doc["verification"]["feasible"] is True and doc["verification"]["max_deficit"] <= 0
    assert isinstance(doc["solution"]["cost"], float)
    assert events[-1]["cost"] == doc["solution"]["cost"]
    assert sum(row["cost"] for row in doc["solution"]["pipes"]) == pytest.approx(doc["solution"]["cost"])
    assert [a["algorithm"] for a in doc["attempts"]] == ["UH", "NSGA2", "FLS-H"]
    assert doc["algorithms"]["NSGA2"]["attempts"] == 1


def test_solve_infeasible_exit_code(small_project, tmp_path):
    text = small_project.read_text(encoding="utf-8")
    small_project.write_text(text.replace("2 30", "2 500"), encoding="utf-8")
    out = tmp_path / "r.json"
    assert cli.main(["solve", str(small_project), "--output", str(out)]) == cli.EXIT_INFEASIBLE
    assert strict_load(out)["status"] == "infeasible"


def test_unwritable_output_is_an_error(small_project, tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    code = cli.main(["solve", str(small_project), "--output", str(blocker / "r.json"),
                     "--progress", "jsonl"])
    assert code == cli.EXIT_ERROR
    last = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert last["type"] == "finished" and last["status"] == "error"


def test_cancel_through_stdin(examples, tmp_path):
    results = tmp_path / "r.json"
    process = subprocess.Popen(
        [sys.executable, "-m", "ppno.cli", "solve", str(examples / "example_3.pno"), "--output",
         str(results), "--progress", "jsonl", "--stdin-control"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    assert process.stdout is not None and process.stdin is not None
    for line in process.stdout:  # wait until the optimization has started
        if json.loads(line)["type"] == "progress":
            break
    process.stdin.write("cancel\n")
    process.stdin.flush()
    remaining = process.stdout.read()
    assert process.wait(timeout=60) == cli.EXIT_CANCELLED
    assert json.loads(remaining.splitlines()[-1])["status"] == "cancelled"
    assert strict_load(results)["status"] == "cancelled"


def test_scn_export_and_legacy_form(examples, tmp_path, capsys):
    out = tmp_path / "scn"
    code = cli.main(["solve", str(examples / "example_1.pno"), "--export-scn", str(out),
                     "--retries", "1", "--max-time", "2", "--seed", "1"])
    assert code == 0
    scn = (out / "HAN_result_NSGA2.scn").read_text(encoding="utf-8")
    assert scn.startswith("[DIAMETERS]") and "[ROUGHNESS]" in scn
    small = tmp_path / "small.pno"
    small.write_text((examples / "example_2.pno").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "NYT.inp").write_bytes((examples / "NYT.inp").read_bytes())
    (tmp_path / "example_2.pnc").write_bytes((examples / "example_2.pnc").read_bytes())
    assert cli.main([str(small)]) == 0
    assert "TOTAL NETWORK COST" in capsys.readouterr().err


def test_usage_errors_and_json_safety():
    with pytest.raises(SystemExit) as info:
        cli.main(["solve"])
    assert info.value.code == cli.EXIT_USAGE
    for option, value in (("--max-time", "-1"), ("--max-time", "inf"), ("--retries", "0")):
        with pytest.raises(SystemExit) as info:
            cli.main(["solve", "x.pno", option, value])
        assert info.value.code == cli.EXIT_USAGE
    assert cli.json_safe({"a": math.inf, "b": [math.nan, 1.5]}) == {"a": None, "b": [None, 1.5]}


def test_engine_runs_without_tkinter(small_project, tmp_path):
    code = (
        "import sys; sys.modules['tkinter'] = None\n"
        "from ppno import cli\n"
        f"raise SystemExit(cli.main(['validate', r'{small_project}']))\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path)
    assert done.returncode == 0, done.stderr


def test_failed_export_keeps_the_result(examples, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    out = tmp_path / "r.json"
    code = cli.main(["solve", str(examples / "example_1.pno"), "--output", str(out),
                     "--export-scn", str(blocker / "scn"), "--retries", "1", "--max-time", "2",
                     "--seed", "1"])
    document = strict_load(out)
    assert code == 0 and document["status"] == "success"
    assert document["exports"] == []
    assert any(item["code"] == "export_failed" for item in document["diagnostics"])


def test_solve_never_leaves_results_of_an_earlier_run(small_project, tmp_path, capsys):
    out = tmp_path / "r.json"
    out.write_text('{"run_id": "old"}', encoding="utf-8")
    small_project.write_text(small_project.read_text(encoding="utf-8").replace("3 A", "999 A"),
                             encoding="utf-8")
    assert cli.main(["solve", str(small_project), "--output", str(out), "--progress", "jsonl"]) == 3
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert strict_load(out)["run_id"] == events[0]["run_id"] != "old"

    blocked = tmp_path / "folder"
    blocked.mkdir()  # the output path cannot be removed or replaced
    assert cli.main(["solve", str(small_project), "--output", str(blocked), "--progress", "jsonl"]) == 1
    last = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert last["type"] == "finished" and last["status"] == "error"
