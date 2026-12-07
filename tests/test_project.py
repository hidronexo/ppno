from pathlib import Path

import pytest

from ppno.project import (
    load_project,
    parse_sections,
    read_catalog,
    read_text,
    resolve_reference,
    tokenize,
)
from ppno.solvers import ALGORITHMS


def codes(issues):
    return [issue.code for issue in issues if issue.is_error]


@pytest.mark.parametrize(
    "data",
    [
        "﻿PVC 100 120 10\n".encode("utf-8"),
        "PVC 100 120 10\n".encode("utf-16"),
        "PVC 100 120 10 ; diámetro\n".encode("cp1252"),
    ],
)
def test_read_text_handles_bom_utf16_and_cp1252(tmp_path, data):
    path = tmp_path / "c.pnc"
    path.write_bytes(data)
    assert read_text(path).lstrip("﻿").startswith("PVC 100")
    groups, issues = read_catalog(path)
    assert not codes(issues)
    assert groups["PVC"][0].diameter == 100.0


def test_tokenize_and_sections():
    assert tokenize("a, b\tc  d") == ("a", "b", "c", "d")
    sections, orphans = parse_sections("x\n[A]\n1 ; c\n\n[b]\n2\n[TITLE]\nCase; 2\n\n[C]\n3\n[END]\n[D]\n4\n")
    assert sections == {"A": [(3, "1")], "B": [(6, "2")], "TITLE": [(8, "Case; 2")], "C": [(11, "3")],
                        "END": []}
    assert orphans == [(1, "x")]


@pytest.mark.parametrize(
    "row, code",
    [
        ("PVC 100 120", "catalog_columns"),
        ("PVC 100 120 10 extra", "catalog_columns"),
        ("PVC abc 120 10", "catalog_number"),
        ("PVC nan 120 10", "catalog_number"),
        ("PVC 100 inf 10", "catalog_number"),
        ("PVC -1 120 10", "catalog_range"),
        ("[SECTION]", "catalog_section_header"),
    ],
)
def test_catalog_errors_are_located(tmp_path, row, code):
    path = tmp_path / "c.pnc"
    path.write_text("PVC 50 120 5\n" + row + "\n", encoding="utf-8")
    _, issues = read_catalog(path)
    error = next(issue for issue in issues if issue.is_error)
    assert error.code == code
    assert error.line == 2
    assert error.file == str(path)


def test_catalog_order_and_price_warning(tmp_path):
    path = tmp_path / "c.pnc"
    path.write_text("A 100 1 10\nA 90 1 12\nB 100 1 10\nB 200 1 9\n", encoding="utf-8")
    _, issues = read_catalog(path)
    assert [(i.severity, i.code, i.line) for i in issues] == [
        ("error", "catalog_order", 2),
        ("warning", "catalog_price_order", 4),
    ]


def test_empty_catalog(tmp_path):
    path = tmp_path / "c.pnc"
    path.write_text("; nothing\n", encoding="utf-8")
    assert codes(read_catalog(path)[1]) == ["catalog_empty"]


def test_load_valid_project_resolves_from_project_folder(small_project, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # any working directory
    project, issues = load_project(small_project, ALGORITHMS)
    assert project is not None and not codes(issues)
    assert project.inp_path == (small_project.parent / "HAN.inp").resolve()
    assert [p.pipe_id for p in project.pipes] == ["1", "2", "3"]
    assert project.pressures[0].min_pressure == 30.0
    assert list(project.catalog) == ["A"]


def test_project_folder_takes_precedence_over_cwd(small_project, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    (other / "pipes.pnc").write_text("Z 1 1 1\n", encoding="utf-8")
    monkeypatch.chdir(other)
    assert resolve_reference("pipes.pnc", small_project) == small_project.parent / "pipes.pnc"


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_project_errors_are_structured(small_project):
    path = write(
        small_project,
        "orphan\n[PROJECT]\napplication = other\n[INP]\nHAN.inp\nsecond.inp\n"
        "[OPTIONS]\nAlgorithm DE FOO\nSeed 3\n[PIPE_CATALOG]\npipes.pnc\n[EXTRA]\nx\n"
        "[PIPES]\n1 A\n1 A\n2 B\n3\n[PRESSURES]\n2 abc\n3 nan\n4 30\n4 30\n[END]\n",
    )
    project, issues = load_project(path, ALGORITHMS)
    assert project is None
    found = {(i.code, i.line) for i in issues}
    assert ("orphan_line", 1) in found
    assert ("multiple_files", 6) in found
    assert ("unknown_algorithm", 8) in found
    assert ("obsolete_option", 8) in found
    assert ("unknown_algorithm", 9) in found
    assert ("duplicate_pipe", 16) in found
    assert ("unknown_group", 17) in found
    assert ("pipe_syntax", 18) in found
    assert ("pressure_number", 20) in found
    assert ("pressure_number", 21) in found
    assert ("duplicate_node", 23) in found
    obsolete = {i.section for i in issues if i.code == "obsolete_section"}
    assert obsolete == {"PROJECT", "END"}
    assert any(i.code == "unknown_section" and i.severity == "warning" for i in issues)


def test_missing_files_and_suffixes(small_project, tmp_path):
    assert codes(load_project(tmp_path / "x.txt")[1]) == ["project_suffix"]
    assert codes(load_project(tmp_path / "x.pno")[1]) == ["file_not_found"]
    text = small_project.read_text(encoding="utf-8")
    write(small_project, text.replace("pipes.pnc", "pipes.cat").replace("HAN.inp", "missing.inp"))
    found = codes(load_project(small_project)[1])
    assert "file_suffix" in found and "file_not_found" in found


def test_empty_sections(small_project):
    write(small_project, "[TITLE]\nx\n[INP]\nHAN.inp\n"
                         "[PIPE_CATALOG]\npipes.pnc\n[PIPES]\n[PRESSURES]\n")
    found = codes(load_project(small_project)[1])
    assert found.count("missing_section") == 2


def test_title_and_plain_algorithm_list(small_project):
    text = small_project.read_text(encoding="utf-8").replace(
        "[TITLE]\nSmall case\n", "[TITLE]\nSmall case; Hanoi\nDesign data: 30 m minimum\n")
    write(small_project, text + "\n[OPTIONS]\nnsga2 DE\nDE\n")
    project, issues = load_project(small_project, ALGORITHMS)
    assert project is not None and not codes(issues)
    assert project.name == "Small case; Hanoi"
    assert project.title == "Small case; Hanoi\nDesign data: 30 m minimum"
    assert project.algorithms == ["NSGA2", "DE"]


def test_title_is_optional(small_project):
    write(small_project, small_project.read_text(encoding="utf-8").replace("[TITLE]\nSmall case\n", ""))
    project, issues = load_project(small_project, ALGORITHMS)
    assert project is not None and not codes(issues)
    assert project.name == "case" and project.title == ""


def test_unreadable_inputs_are_reported(small_project, monkeypatch):
    from ppno import project as module

    real_read = module.InputSnapshot.read_bytes

    def deny(self, path):
        if Path(path).suffix in (".pnc", ".inp"):
            raise PermissionError("access denied")
        return real_read(self, path)

    monkeypatch.setattr(module.InputSnapshot, "read_bytes", deny)
    project, issues = load_project(small_project, ALGORITHMS)
    assert project is None
    unreadable = {(i.code, i.section) for i in issues}
    assert ("file_unreadable", "INP") in unreadable and ("file_unreadable", "PIPE_CATALOG") in unreadable


def test_unreadable_project_file(small_project, monkeypatch):
    from ppno import project as module

    def deny(self, path):
        raise PermissionError("access denied")

    monkeypatch.setattr(module.InputSnapshot, "read_bytes", deny)
    project, issues = load_project(small_project, ALGORITHMS)
    assert project is None and codes(issues) == ["file_unreadable"]


def test_snapshot_hashes_the_bytes_it_returns(tmp_path):
    import hashlib

    from ppno.project import InputSnapshot

    path = tmp_path / "a.inp"
    path.write_bytes(b"first")
    snapshot = InputSnapshot()
    assert snapshot.read_bytes(path) == b"first"
    path.write_bytes(b"second")
    assert snapshot.read_bytes(path) == b"first"
    assert snapshot.sha256(path) == hashlib.sha256(b"first").hexdigest()
    assert snapshot.changed() == [path.resolve()]
    work = tmp_path / "work"
    work.mkdir()
    copy = snapshot.write_copy(path, work)
    assert copy == work / "a.inp" and copy.read_bytes() == b"first"
