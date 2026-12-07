import subprocess
import sys
import time
from pathlib import Path

import pytest

from ppno_ui import gui
from ppno_ui.gui import (
    catalog_rows,
    engine_command,
    network_ids,
    portable_reference,
    project_payload,
    read_text,
    render_project,
    save_text,
)


def test_save_text_replaces_document_atomically(tmp_path):
    path = tmp_path / "problem.pno"
    path.write_text("old", encoding="utf-8")
    save_text(path, "new\n")
    assert path.read_text(encoding="utf-8") == "new\n"


def test_render_project_preserves_comments_and_unknown_sections():
    source = """; heading
[TITLE]
Case A

[PROJECT]
application = ppno
name = Test project

[INP]
old.inp ; retained note

[OPTIONS]
Algorithm DE

[EXTRA]
keep this

[PIPES]
1 old

[END]
; trailer
[AFTER]
untouched 1
"""
    rendered = render_project(source, "Case B\nData; 30 m", "network.inp", "pipes.pnc", ["DA", "PSO"],
                              [("P1", "PVC")], [("J1", "25.0")])
    assert rendered.startswith("; heading\n[TITLE]\nCase B\nData; 30 m\n\n")
    assert "Case A" not in rendered
    assert "[PROJECT]" not in rendered and "name = Test project" not in rendered
    assert "[END]" not in rendered
    assert "; retained note" in rendered
    assert "[OPTIONS]\nDA PSO\n" in rendered and "Algorithm" not in rendered
    assert "[EXTRA]\nkeep this" in rendered
    assert "[PIPE_CATALOG]\npipes.pnc" in rendered
    assert "[PIPES]\nP1    PVC" in rendered
    assert "[PRESSURES]\nJ1    25.0" in rendered
    assert "old.inp" not in rendered
    # Text after the obsolete [END] survives as comments.
    assert rendered.endswith("; trailer\n; [AFTER]\n; untouched 1\n")


def test_render_adds_title_first_and_migrates_project_name(tmp_path):
    old = tmp_path / "old.pno"
    old.write_text("[PROJECT]\napplication = ppno\nname = Legacy case\n[INP]\na.inp\n[END]\n",
                   encoding="utf-8")
    payload = project_payload(old)
    assert payload["title"] == "Legacy case"
    rendered = render_project(payload["source"], payload["title"], "a.inp", "b.pnc", [], [], [])
    assert rendered.startswith("[TITLE]\nLegacy case\n\n[INP]\na.inp\n")
    assert "[OPTIONS]" in rendered and "[PIPE_CATALOG]\nb.pnc" in rendered


def test_render_roundtrip_keeps_example_information(examples):
    path = examples / "example_3.pno"
    payload = project_payload(path)
    rendered = render_project(payload["source"], payload["title"], portable_reference(payload["inp"], path),
                              portable_reference(payload["catalog"], path), payload["algorithms"],
                              payload["pipes"], payload["pressures"])
    target = path.with_name("copy.pno")
    target.write_text(rendered, encoding="utf-8")
    reread = project_payload(target)
    def headers(text):
        return [line.strip() for line in text.splitlines() if line.startswith("[")]

    assert headers(rendered) == headers(payload["source"])  # same sections, same order
    assert rendered.startswith("[TITLE]\nOptimization of the Balerma Irrigation Network\n")
    for key in ("title", "algorithms", "pipes", "pressures", "inp", "catalog"):
        assert reread[key] == payload[key]
    original_comments = [line for line in payload["source"].splitlines() if line.startswith(";")]
    assert original_comments == [line for line in rendered.splitlines() if line.startswith(";")]


def test_network_ids_reads_only_junctions_and_pipes(tmp_path):
    inp = tmp_path / "network.inp"
    inp.write_text("[JUNCTIONS]\nJ1 10 2\nJ2 11 3\n[RESERVOIRS]\nR1 100\n[PIPES]\n"
                   "P1 J1 J2 100 50 100 0 Open\n[PUMPS]\nPU1 J1 R1 HEAD C1\n", encoding="utf-8")
    assert network_ids(inp) == (["J1", "J2"], ["P1"])


def test_network_ids_rejects_duplicates(tmp_path):
    inp = tmp_path / "network.inp"
    inp.write_text("[JUNCTIONS]\nJ1 1 1\nJ1 1 1\n[PIPES]\nP1 J1 J1 1 1 1 0 Open\n")
    with pytest.raises(ValueError, match="duplicado"):
        network_ids(inp)


def test_catalog_rows_and_project_payload(tmp_path):
    inp = tmp_path / "network.inp"
    inp.write_text("[JUNCTIONS]\nJ1 1 1\n[PIPES]\nP1 J1 J1 1 1 1 0 Open\n")
    catalog = tmp_path / "pipes.pnc"
    catalog.write_bytes("﻿; comentario\nPVC 100 120 10.5\nPVC 150 120 15.0\n".encode("utf-8"))
    project = tmp_path / "problem.pno"
    project.write_text("[TITLE]\nTest project\nSecond line; with semicolon\n\n[INP]\nnetwork.inp\n"
                       "[OPTIONS]\nDE, PSO\n[PIPE_CATALOG]\npipes.pnc\n[PIPES]\nP1 PVC\n"
                       "[PRESSURES]\nJ1 30\n", encoding="utf-8")
    assert catalog_rows(catalog)[0] == ("PVC", "100", "120", "10.5")
    payload = project_payload(project)
    assert payload["inp"] == inp
    assert payload["catalog"] == catalog
    assert payload["algorithms"] == ["DE", "PSO"]
    assert payload["title"] == "Test project\nSecond line; with semicolon"
    assert payload["pipes"] == [("P1", "PVC")]
    assert payload["pressures"] == [("J1", "30")]
    assert portable_reference(inp, project) == "network.inp"


def test_catalog_rows_rejects_invalid_shape(tmp_path):
    catalog = tmp_path / "pipes.pnc"
    catalog.write_text("PVC 100 120\n")
    with pytest.raises(ValueError, match="esperaban"):
        catalog_rows(catalog)


def test_read_text_cp1252(tmp_path):
    path = tmp_path / "a.pno"
    path.write_bytes("name = Diseño\n".encode("cp1252"))
    assert read_text(path) == "name = Diseño\n"


def test_ui_does_not_import_engine_dependencies():
    code = (
        "import sys, ppno_ui.gui\n"
        "bad = [m for m in ('ppno', 'numpy', 'scipy', 'pygmo', 'entoolkit') if m in sys.modules]\n"
        "assert not bad, bad\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_engine_command_uses_this_interpreter():
    command = engine_command("validate", "x.pno")
    assert command[1:] == ["-m", "ppno.cli", "validate", "x.pno"]
    assert Path(command[0]).parent == Path(sys.executable).parent


# ------------------------------------------------------------------ end to end


@pytest.fixture
def editor(monkeypatch):
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"No display: {exc}")
    root.withdraw()
    messages = []
    for name in ("showinfo", "showerror", "showwarning"):
        monkeypatch.setattr(gui.messagebox, name, lambda title, text, _n=name: messages.append((_n, title, text)))
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a: True)
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a: False)
    instance = gui.ProjectEditor(root)
    instance.messages = messages
    yield instance
    if instance.engine is not None:
        instance.engine.kill()
    root.destroy()


def wait_engine(editor, timeout=300):
    end = time.monotonic() + timeout
    while editor.busy and time.monotonic() < end:
        editor.root.update()
        time.sleep(0.02)
    assert not editor.busy, "engine did not finish"


def test_save_validate_solve_and_show_results(editor, examples):
    path = examples / "example_1.pno"
    editor.load(path)
    assert not editor.messages
    editor.algorithms["NSGA2"].set(False)  # stage 1 only keeps the test fast
    editor.mark_dirty()
    editor.validate()  # saves first
    assert project_payload(path)["algorithms"] == []
    wait_engine(editor)
    assert editor.messages[-1][0] == "showinfo", editor.messages
    assert editor.validation_path is not None and editor.validation_path.is_file()
    assert str(editor.run_button.cget("state")) == "normal"

    editor.optimize()
    wait_engine(editor)
    assert editor.results_path is not None and editor.results_path.is_file()
    assert len(editor.solution_tree.get_children()) == 34
    assert len(editor.nodes_tree.get_children()) == 31
    assert editor.summary_tree.get_children()
    assert editor.cost_text.get().startswith("Coste total")
    log = editor.log.get("1.0", "end")
    assert "UNIT HEADLOSS" in log

    # Reopen the saved project: same selections as edited.
    editor.load(path)
    assert not editor.algorithms["NSGA2"].get()
    assert editor.title_value.startswith("Optimization of the Hanoi Network")
    assert len(editor._tree_values(editor.pipe_tree, selected_only=True)) == 34


def test_external_change_invalidates_validation(editor, examples):
    path = examples / "example_2.pno"
    editor.load(path)
    editor.validate()
    wait_engine(editor)
    with (examples / "example_2.pnc").open("a", encoding="utf-8") as handle:
        handle.write("; changed\n")
    editor.optimize()
    assert editor.messages[-1][1] == "Validación caducada"
    assert str(editor.run_button.cget("state")) == "disabled"


def test_invalid_project_shows_engine_issues(editor, examples):
    path = examples / "example_2.pno"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("101    NYT", "101    NOPE"), encoding="utf-8")
    editor.load(path)
    editor.validate()
    wait_engine(editor)
    kind, title, text = editor.messages[-1]
    assert kind == "showerror" and "NOPE" in text and "línea" in text
    assert editor.validated_fingerprint is None


def test_cancel_from_gui(editor, examples):
    path = examples / "example_3.pno"
    editor.load(path)
    editor.validate()
    wait_engine(editor)
    editor.optimize()
    end = time.monotonic() + 60
    while time.monotonic() < end and "Etapa 1" not in editor.progress_text.get():
        editor.root.update()
        time.sleep(0.02)
    editor.cancel()
    wait_engine(editor, timeout=60)
    assert editor.status.get() == gui.EXIT_MESSAGES[5]


def test_window_icon_is_set(editor):
    assert gui.ASSETS.joinpath("ppno-256.png").is_file()
    assert len(editor._icons) == 2 and editor._icons[0].width() == 256


def test_package_runs_as_module():
    import importlib.util

    assert importlib.util.find_spec("ppno_ui.__main__") is not None
