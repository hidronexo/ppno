"""Native structured editor for PPNO projects.

The interface edits ``.pno`` files and runs the PPNO engine as a separate
process (``python -m ppno.cli``) with the interpreter of the installation.
It never imports the engine or its numerical dependencies: it talks to it
only through command-line arguments, JSON files and JSON Lines events.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from datetime import datetime
from functools import partial
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from hidronexo_runtime import atomic_write_text, configure_logging, paths_for

logger = logging.getLogger("ppno_ui")

ALGORITHMS = ("DE", "DA", "NSGA2", "MOEAD", "MACO", "PSO")
CONTRACT_MAJOR = "1"
RESULTS_CONTRACT = "ppno.results"
VALIDATION_CONTRACT = "ppno.validation"
STATUS_EXIT_CODES = {"success": 0, "error": 1, "invalid": 3, "infeasible": 4, "cancelled": 5}
EXIT_MESSAGES = {
    0: "Optimización finalizada correctamente.",
    1: "El motor terminó con un error.",
    2: "El motor rechazó los argumentos.",
    3: "El proyecto no es válido o cambió tras la validación.",
    4: "No se encontró un diseño hidráulicamente factible.",
    5: "Optimización cancelada.",
}
STAGES = {"heuristic": "Etapa 1 (UH)", "global": "Etapa 2", "refinement": "Refinamiento FLS-H"}
CANCEL_GRACE_MS = 15000
ICON_FILES = ("ppno-256.png", "ppno-32.png")
ASSETS = Path(__file__).resolve().parent / "assets"
DEFAULT_TITLE = "Nuevo problema de optimización"
TEMPLATE = f"""[TITLE]
{DEFAULT_TITLE}

[INP]

[OPTIONS]
; DE DA NSGA2 MOEAD MACO PSO

[PIPE_CATALOG]

[PIPES]

[PRESSURES]
"""
OBSOLETE_SECTIONS = ("[PROJECT]", "[END]")
OBSOLETE_OPTION_KEYS = {"ALGORITHM", "ALGORITHMS"}


# ----------------------------------------------------------- light text model


def read_text(path: Path) -> str:
    """Read a text input with the same encoding fallbacks as the engine."""
    raw = Path(path).read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if b"\x00" in raw:
        return raw.decode("utf-16-le", "replace")
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeError:
            continue
    return raw.decode("latin-1")


def save_text(path: Path, text: str) -> None:
    """Atomically replace a UTF-8 text document."""
    atomic_write_text(Path(path), text)


def _tokens(data: str) -> List[str]:
    return [token for token in data.replace(",", " ").split() if token]


def _sections(text: str) -> Dict[str, List[str]]:
    """Data lines per upper-case section; [TITLE] lines keep their text verbatim."""
    result: Dict[str, List[str]] = {}
    current: Optional[str] = None
    for raw in text.splitlines():
        data = raw.split(";", 1)[0].strip()
        if data.startswith("[") and data.endswith("]"):
            current = data.strip("[] ").upper()
            if current == "END":  # obsolete terminator: the old format ignored the rest
                break
            result.setdefault(current, [])
            continue
        if current == "TITLE":
            data = raw.strip()
        if data and current is not None:
            result[current].append(data)
    return result


def _data_lines(values: Iterable[Sequence[object]]) -> List[str]:
    return ["    ".join(str(value) for value in row) for row in values]


def render_project(
    source: str,
    title: str,
    inp_reference: str,
    catalog_reference: str,
    algorithms: Sequence[str],
    pipes: Sequence[Tuple[str, str]],
    pressures: Sequence[Tuple[str, str]],
) -> str:
    """Update the editable sections while retaining comments and unknown sections.

    Obsolete [PROJECT] and [END] headers are dropped; text that followed [END]
    is kept as comments.
    """
    title_lines = [line.rstrip() for line in title.strip().splitlines()]
    replacements = {
        "[TITLE]": title_lines,
        "[INP]": [inp_reference],
        "[OPTIONS]": [" ".join(algorithms)] if algorithms else [],
        "[PIPE_CATALOG]": [catalog_reference],
        "[PIPES]": _data_lines(pipes),
        "[PRESSURES]": _data_lines(pressures),
    }
    output: List[str] = []
    trailer: List[str] = []
    seen = set()
    section: Optional[str] = None
    inserted = False

    for raw in source.splitlines():
        data = raw.split(";", 1)[0].strip()
        if section == "[END]":
            # The old format ignored everything after [END]: keep it as comments.
            trailer.append(raw if not data or raw.lstrip().startswith(";") else "; " + raw)
            continue
        if data.startswith("[") and data.endswith("]"):
            if section in replacements and not inserted:
                output.extend(replacements[section])
                inserted = True
            section = data.upper()
            inserted = False
            if section in OBSOLETE_SECTIONS:
                continue
            output.append(raw)
            if section in replacements:
                seen.add(section)
            continue
        if section == "[PROJECT]":
            continue
        if section == "[TITLE]":
            if raw.strip():
                if not inserted:
                    output.extend(replacements[section])
                    inserted = True
                continue
            output.append(raw)
            continue
        if section in replacements and data:
            # Standalone and trailing comments survive structured editing.
            if ";" in raw:
                output.append(";" + raw.split(";", 1)[1])
            if not inserted:
                output.extend(replacements[section])
                inserted = True
            continue
        output.append(raw)

    if section in replacements and not inserted:
        output.extend(replacements[section])

    if "[TITLE]" not in seen:
        output[0:0] = ["[TITLE]", *title_lines, ""]
    for header, values in replacements.items():
        if header not in seen and header != "[TITLE]":
            output.extend(["", header, *values])
    if trailer:
        output.extend(["", *trailer])
    return "\n".join(output).rstrip() + "\n"


def network_ids(path: Path) -> Tuple[List[str], List[str]]:
    """Return junction and pipe IDs from an EPANET INP without opening EPANET."""
    result: Dict[str, List[str]] = {"JUNCTIONS": [], "PIPES": []}
    seen: Dict[str, Set[str]] = {name: set() for name in result}
    section = ""
    for raw in read_text(Path(path)).splitlines():
        data = raw.split(";", 1)[0].strip()
        if not data:
            continue
        if data.startswith("[") and data.endswith("]"):
            section = data.strip("[] ").upper()
            continue
        if section in result:
            identifier = data.split()[0]
            if identifier in seen[section]:
                raise ValueError(f"Identificador duplicado en [{section}]: {identifier}")
            seen[section].add(identifier)
            result[section].append(identifier)
    if not result["JUNCTIONS"] or not result["PIPES"]:
        raise ValueError("El INP debe contener las secciones [JUNCTIONS] y [PIPES].")
    return result["JUNCTIONS"], result["PIPES"]


def catalog_rows(path: Path) -> List[Tuple[str, str, str, str]]:
    """Read the four columns of a PPNO pipe catalog for display."""
    rows: List[Tuple[str, str, str, str]] = []
    for line_number, raw in enumerate(read_text(Path(path)).splitlines(), 1):
        data = raw.split(";", 1)[0].strip()
        if not data:
            continue
        values = _tokens(data)
        if len(values) != 4:
            raise ValueError(f"Línea {line_number}: se esperaban grupo, diámetro, rugosidad y precio.")
        try:
            [float(value) for value in values[1:]]
        except ValueError as exc:
            raise ValueError(f"Línea {line_number}: valores numéricos no válidos.") from exc
        rows.append((values[0], values[1], values[2], values[3]))
    if not rows:
        raise ValueError("El catálogo no contiene alternativas de tubería.")
    return rows


def resolve_reference(reference: str, project_path: Path) -> Path:
    """Resolve a project reference with the same precedence as the engine."""
    candidate = Path(reference.strip().strip("\"'"))
    if candidate.is_absolute():
        return candidate
    base = Path(project_path).resolve().parent
    choices = (base / candidate, Path.cwd() / candidate, base / candidate.name)
    return next((path for path in choices if path.exists()), choices[0])


def portable_reference(path: Path, project_path: Path) -> str:
    """Prefer a project-relative reference and use forward slashes in the document."""
    try:
        return Path(os.path.relpath(path, Path(project_path).parent)).as_posix()
    except ValueError:
        return str(path)


def project_payload(path: Path) -> Dict[str, Any]:
    """Load the fields edited by the GUI from an existing .pno project."""
    path = Path(path)
    source = read_text(path)
    sections = _sections(source)

    def first_value(name: str) -> str:
        values = sections.get(name, [])
        return values[0] if values else ""

    algorithms: List[str] = []
    for raw in sections.get("OPTIONS", []):
        tokens = _tokens(raw.replace("=", " "))
        if tokens and tokens[0].upper() in OBSOLETE_OPTION_KEYS:
            tokens = tokens[1:]
        algorithms.extend(token.upper() for token in tokens)

    title = "\n".join(sections.get("TITLE", []))
    if not title:  # migrate the name of the obsolete [PROJECT] section
        for raw in sections.get("PROJECT", []):
            key, _, value = raw.partition("=")
            if key.strip().lower() == "name" and value.strip():
                title = value.strip().strip("\"'")

    def pairs(name: str) -> List[Tuple[str, str]]:
        rows = []
        for raw in sections.get(name, []):
            fields = _tokens(raw)
            if len(fields) >= 2:
                rows.append((fields[0], fields[1]))
        return rows

    inp_raw = first_value("INP")
    catalog_raw = first_value("PIPE_CATALOG")
    return {
        "source": source,
        "title": title,
        "inp": resolve_reference(inp_raw, path) if inp_raw else None,
        "catalog": resolve_reference(catalog_raw, path) if catalog_raw else None,
        "algorithms": list(dict.fromkeys(algorithms)),
        "pipes": pairs("PIPES"),
        "pressures": pairs("PRESSURES"),
    }


def file_fingerprint(paths: Sequence[Optional[Path]]) -> str:
    digest = hashlib.sha256()
    for path in paths:
        if path is None or not Path(path).is_file():
            return ""
        digest.update(Path(path).read_bytes())
    return digest.hexdigest()


# --------------------------------------------------------------- engine client


def engine_command(*arguments: str) -> List[str]:
    """Command line of the engine using the interpreter of this installation."""
    executable = Path(sys.executable)
    if executable.name.lower() == "pythonw.exe" and (executable.parent / "python.exe").exists():
        executable = executable.parent / "python.exe"
    return [str(executable), "-m", "ppno.cli", *arguments]


def run_directory(project: Path) -> Path:
    """Create and return a new, empty folder for one engine run."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = project.parent / f"{project.stem}_runs"
    base.mkdir(parents=True, exist_ok=True)
    suffix = 1
    while True:
        folder = base / (stamp if suffix == 1 else f"{stamp}-{suffix}")
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            suffix += 1


def check_results(document: Dict[str, Any], exit_code: int, run_id: Optional[str],
                  finished: Optional[Dict[str, Any]]) -> Optional[str]:
    """Return why ``document`` is not the result of this run, or ``None``.

    The document must come from the run that announced ``run_id`` and agree
    with the process exit code and with the final ``finished`` event.
    """
    if document.get("contract") != RESULTS_CONTRACT:
        return "El archivo no es un documento de resultados de PPNO."
    if str(document.get("contract_version", "")).split(".")[0] != CONTRACT_MAJOR:
        return f"Versión de contrato no admitida: {document.get('contract_version')}"
    if not run_id:
        return "El motor no comunicó el identificador de la ejecución."
    if document.get("run_id") != run_id:
        return "El resultado pertenece a otra ejecución."
    status = document.get("status")
    if status not in STATUS_EXIT_CODES:
        return f"Estado de resultado desconocido: {status}"
    if document.get("exit_code") != exit_code or STATUS_EXIT_CODES[status] != exit_code:
        return (f"El resultado ({status}, código {document.get('exit_code')}) no coincide "
                f"con el código de salida del motor ({exit_code}).")
    if finished is None:
        return "El motor terminó sin emitir el evento final."
    if finished.get("status") != status or finished.get("exit_code") != exit_code:
        return "El evento final del motor no coincide con el resultado."
    return None


class EngineProcess:
    """Run one engine command and forward its output to a queue.

    stdout (JSON Lines events) and stderr (logs) are read by two threads so
    neither pipe can fill up and block the engine. Tk widgets are never
    touched from these threads.
    """

    def __init__(self, command: Sequence[str], events: "queue.Queue[Tuple[str, Any]]",
                 cwd: Optional[Path] = None):
        self.events = events
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        environment = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        self.process = subprocess.Popen(
            list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=cwd,
            creationflags=flags, env=environment,
        )
        self._readers = [
            threading.Thread(target=self._read_events, daemon=True),
            threading.Thread(target=self._read_logs, daemon=True),
        ]
        for reader in self._readers:
            reader.start()
        threading.Thread(target=self._wait, daemon=True).start()

    def _read_events(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
                if not isinstance(event, dict) or "type" not in event:
                    raise ValueError("missing type")
                if str(event.get("contract_version", "")).split(".")[0] != CONTRACT_MAJOR:
                    raise ValueError(f"unsupported contract {event.get('contract_version')}")
            except ValueError as exc:
                self.events.put(("invalid_event", f"{exc}: {line[:200]}"))
                continue
            self.events.put(("event", event))

    def _read_logs(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self.events.put(("log", line.rstrip("\n")))

    def _wait(self) -> None:
        code = self.process.wait()
        for reader in self._readers:
            reader.join(timeout=5)
        self.events.put(("exit", code))

    def cancel(self) -> None:
        """Ask the engine to stop at its next evaluation."""
        try:
            if self.process.stdin is not None and not self.process.stdin.closed:
                self.process.stdin.write("cancel\n")
                self.process.stdin.flush()
        except OSError:
            pass

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()

    @property
    def running(self) -> bool:
        return self.process.poll() is None


def load_json(path: Path) -> Dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("El documento JSON no es un objeto.")
    if str(data.get("contract_version", "")).split(".")[0] != CONTRACT_MAJOR:
        raise ValueError(f"Versión de contrato no admitida: {data.get('contract_version')}")
    return data


def format_issue(issue: Dict[str, Any]) -> str:
    where = [Path(str(issue["file"])).name] if issue.get("file") else []
    if issue.get("line"):
        where.append(f"línea {issue['line']}")
    if issue.get("section"):
        where.append(f"[{issue['section']}]")
    prefix = "Error" if issue.get("severity") == "error" else "Aviso"
    location = f" ({', '.join(where)})" if where else ""
    return f"{prefix}{location}: {issue.get('message', '')}"


def money(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:,.2f}"


# ---------------------------------------------------------------------- editor


class ProjectEditor:
    """Structured Tk editor with explicit edit, validation and results modes."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.path: Optional[Path] = None
        self.source = TEMPLATE
        self.dirty = False
        self.validation_path: Optional[Path] = None
        self._pending_validation: Optional[Path] = None
        self.validated_fingerprint: Optional[str] = None
        self.engine: Optional[EngineProcess] = None
        self.engine_mode: Optional[str] = None
        self.run_dir: Optional[Path] = None
        self.results_path: Optional[Path] = None
        self.finished_event: Optional[Dict[str, Any]] = None
        self.run_id: Optional[str] = None
        self.events: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self.inp_path: Optional[Path] = None
        self.catalog_path: Optional[Path] = None
        self.algorithms = {name: tk.BooleanVar(value=False) for name in ALGORITHMS}
        self.status = tk.StringVar(value="Cree o abra un problema PPNO.")
        self.cost_text = tk.StringVar(value="Sin resultados")
        self.progress_text = tk.StringVar(value="")

        root.title("Hidronexo PPNO - Optimizador de redes a presión")
        self._set_icon()
        root.geometry("1120x760")
        root.minsize(880, 600)
        root.protocol("WM_DELETE_WINDOW", self.close)

        self._build_menu()
        self.edit_toolbar = ttk.Frame(root, padding=8)
        self.edit_toolbar.pack(fill="x")
        for label, command in (
            ("Nuevo", self.new),
            ("Abrir .pno…", self.open),
            ("Guardar", self.save),
            ("Guardar como…", self.save_as),
            ("Validar", self.validate),
        ):
            ttk.Button(self.edit_toolbar, text=label, command=command).pack(side="left", padx=3)

        self.result_toolbar = ttk.Frame(root, padding=8)
        self.back_button = ttk.Button(self.result_toolbar, text="Volver a edición", command=self.back_to_edit)
        self.back_button.pack(side="left", padx=3)
        self.run_button = ttk.Button(
            self.result_toolbar, text="Optimizar", command=self.optimize, state="disabled"
        )
        self.run_button.pack(side="left", padx=3)
        self.cancel_button = ttk.Button(
            self.result_toolbar, text="Cancelar", command=self.cancel, state="disabled"
        )
        self.cancel_button.pack(side="left", padx=3)
        ttk.Label(self.result_toolbar, textvariable=self.progress_text).pack(side="left", padx=12)

        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=5)
        self._build_project_tab()
        self._set_title_value(DEFAULT_TITLE)
        self.pipe_tree = self._build_assignment_tab("Tuberías", ("use", "id", "group"), (70, 220, 300))
        self.pressure_tree = self._build_assignment_tab(
            "Presiones", ("use", "id", "pressure"), (70, 220, 220)
        )
        self._build_catalog_tab()
        self.edit_tabs = list(self.notebook.tabs())
        self._build_result_tabs()
        self.back_to_edit(initial=True)

        ttk.Label(root, textvariable=self.status, relief="sunken", anchor="w", padding=5).pack(fill="x")

    def _set_icon(self) -> None:
        """Window icon; a missing or unreadable file only loses the icon."""
        try:
            self._icons = [tk.PhotoImage(master=self.root, file=str(ASSETS / name)) for name in ICON_FILES]
            self.root.iconphoto(True, *self._icons)
        except (tk.TclError, OSError) as exc:
            logger.warning("Window icon unavailable: %s", exc)

    # ------------------------------------------------------------------ layout

    def _build_menu(self) -> None:
        menu = tk.Menu(self.root)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="Nuevo", command=self.new)
        file_menu.add_command(label="Abrir…", command=self.open)
        file_menu.add_separator()
        file_menu.add_command(label="Guardar", command=self.save)
        file_menu.add_command(label="Guardar como…", command=self.save_as)
        file_menu.add_separator()
        file_menu.add_command(label="Salir", command=self.close)
        menu.add_cascade(label="Archivo", menu=file_menu)
        run_menu = tk.Menu(menu, tearoff=False)
        run_menu.add_command(label="Validar", command=self.validate)
        run_menu.add_command(label="Optimizar", command=self.optimize)
        run_menu.add_command(label="Cancelar", command=self.cancel)
        menu.add_cascade(label="Ejecutar", menu=run_menu)
        self.root.config(menu=menu)

    def _build_project_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=18)
        self.notebook.add(tab, text="Proyecto")
        self.inp_text = tk.StringVar(value="No seleccionado")
        self.catalog_text = tk.StringVar(value="No seleccionado")
        ttk.Label(tab, text="Título y datos del problema").grid(row=0, column=0, sticky="nw", pady=9)
        self.title_box = tk.Text(tab, height=3, wrap="word", undo=True)
        self.title_box.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(12, 0), pady=9)
        self.title_box.bind("<<Modified>>", self._title_modified)
        for row, (label, variable, command) in enumerate(
            (
                ("Modelo EPANET (.inp)", self.inp_text, self.choose_inp),
                ("Catálogo de tuberías (.pnc)", self.catalog_text, self.choose_catalog),
            )
        ):
            ttk.Label(tab, text=label).grid(row=row + 1, column=0, sticky="w", pady=9)
            ttk.Entry(tab, textvariable=variable, state="readonly").grid(
                row=row + 1, column=1, sticky="ew", padx=12)
            ttk.Button(tab, text="Seleccionar…", command=command).grid(row=row + 1, column=2)
        tab.columnconfigure(1, weight=1)

        algorithms = ttk.LabelFrame(tab, text="Etapa 2 - metaheurísticas opcionales", padding=12)
        algorithms.grid(row=3, column=0, columnspan=3, sticky="ew", pady=18)
        for column, name in enumerate(ALGORITHMS):
            ttk.Checkbutton(
                algorithms, text=name, variable=self.algorithms[name], command=self.mark_dirty
            ).grid(row=0, column=column, padx=10, pady=4)
        ttk.Label(
            tab,
            text=(
                "La etapa 1 (Unit Headloss + FLS-H) siempre se ejecuta. "
                "Las metaheurísticas seleccionadas se añaden como etapa 2."
            ),
            wraplength=760,
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=6)

    @property
    def title_value(self) -> str:
        return self.title_box.get("1.0", "end").strip()

    def _set_title_value(self, text: str) -> None:
        self.title_box.delete("1.0", "end")
        self.title_box.insert("1.0", text)
        self.title_box.edit_modified(False)
        self.title_box.edit_reset()

    def _title_modified(self, _event: Optional[tk.Event] = None) -> None:
        if self.title_box.edit_modified():
            self.title_box.edit_modified(False)
            self.mark_dirty()

    def _build_assignment_tab(self, title: str, columns: Sequence[str], widths: Sequence[int]) -> ttk.Treeview:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text=title)
        frame = ttk.Frame(tab)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=list(columns), show="headings", selectmode="extended")
        labels = {"use": "Usar", "id": "ID EPANET", "group": "Grupo de catálogo", "pressure": "Presión mínima"}
        for name, width in zip(columns, widths, strict=True):
            tree.heading(name, text=labels[name])
            tree.column(name, width=width, anchor="center" if name == "use" else "w")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        tree.bind("<Double-1>", partial(self._edit_tree_cell, tree))
        tree.bind("<space>", partial(self._toggle_selected_event, tree))

        controls = ttk.Frame(tab, padding=(0, 8))
        controls.pack(fill="x")
        ttk.Button(controls, text="Activar selección", command=lambda: self._set_use(tree, True)).pack(
            side="left", padx=3
        )
        ttk.Button(controls, text="Desactivar selección", command=lambda: self._set_use(tree, False)).pack(
            side="left", padx=3
        )
        if "group" in columns:
            self.bulk_group = tk.StringVar()
            self.group_combo = ttk.Combobox(controls, textvariable=self.bulk_group, state="readonly", width=24)
            self.group_combo.pack(side="left", padx=(18, 3))
            ttk.Button(controls, text="Aplicar grupo", command=self.apply_group).pack(side="left")
        else:
            self.bulk_pressure = tk.StringVar(value="30.0")
            ttk.Entry(controls, textvariable=self.bulk_pressure, width=12).pack(side="left", padx=(18, 3))
            ttk.Button(controls, text="Aplicar presión", command=self.apply_pressure).pack(side="left")
        return tree

    def _build_catalog_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text="Catálogo")
        columns = ("group", "diameter", "roughness", "price")
        self.catalog_tree = ttk.Treeview(tab, columns=list(columns), show="headings")
        for name, label in zip(columns, ("Grupo", "Diámetro", "Rugosidad", "Precio unitario"), strict=True):
            self.catalog_tree.heading(name, text=label)
            self.catalog_tree.column(name, width=190, anchor="w")
        scroll = ttk.Scrollbar(tab, orient="vertical", command=self.catalog_tree.yview)
        self.catalog_tree.configure(yscrollcommand=scroll.set)
        self.catalog_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    def _build_result_tabs(self) -> None:
        run_tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(run_tab, text="Ejecución")
        self.log = ScrolledText(run_tab, wrap="none", font=("Consolas", 10), state="disabled")
        self.log.pack(fill="both", expand=True)
        self.run_tab = str(run_tab)

        result_tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(result_tab, text="Solución")
        ttk.Label(result_tab, textvariable=self.cost_text, font=("Segoe UI", 11, "bold")).pack(
            anchor="w", pady=(0, 8)
        )
        panes = ttk.Panedwindow(result_tab, orient="vertical")
        panes.pack(fill="both", expand=True)
        summary_frame = ttk.LabelFrame(panes, text="Resumen de algoritmos", padding=6)
        solution_frame = ttk.LabelFrame(panes, text="Diámetros seleccionados", padding=6)
        nodes_frame = ttk.LabelFrame(panes, text="Verificación de presiones", padding=6)
        panes.add(summary_frame, weight=1)
        panes.add(solution_frame, weight=3)
        panes.add(nodes_frame, weight=2)
        self.summary_tree = self._table(
            summary_frame,
            ("algorithm", "attempt", "success", "time", "simulations", "cost"),
            ("Algoritmo", "Intento", "Éxito", "Tiempo (s)", "Simulaciones", "Coste"),
        )
        self.solution_tree = self._table(
            solution_frame,
            ("id", "group", "diameter", "roughness", "length", "price", "total"),
            ("Tubería", "Grupo", "Diámetro", "Rugosidad", "Longitud", "Precio", "Total"),
        )
        self.nodes_tree = self._table(
            nodes_frame,
            ("node", "required", "computed", "margin"),
            ("Nudo", "Presión mínima", "Presión mínima calculada", "Margen"),
        )
        self.result_tab = str(result_tab)

    def _table(self, parent: tk.Misc, columns: Sequence[str], labels: Sequence[str]) -> ttk.Treeview:
        tree = ttk.Treeview(parent, columns=list(columns), show="headings")
        for index, (name, label) in enumerate(zip(columns, labels, strict=True)):
            tree.heading(name, text=label)
            tree.column(name, width=120, anchor="w" if index == 0 else "e")
        scroll = ttk.Scrollbar(parent, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        return tree

    # ----------------------------------------------------------------- editing

    def mark_dirty(self) -> None:
        self.dirty = True
        self.invalidate()
        self._update_title()

    def invalidate(self) -> None:
        """Forget the last validation: data changed or files may have changed."""
        self.validated_fingerprint = None
        self.validation_path = None
        self.run_button.configure(state="disabled")

    def _update_title(self) -> None:
        name = self.path.name if self.path else "sin título.pno"
        marker = " *" if self.dirty else ""
        self.root.title(f"Hidronexo PPNO - {name}{marker}")

    def _clear_tree(self, tree: ttk.Treeview) -> None:
        tree.delete(*tree.get_children())

    def _tree_values(self, tree: ttk.Treeview, selected_only: bool = False) -> List[Tuple[str, ...]]:
        rows = []
        for item in tree.get_children():
            values = tuple(str(value) for value in tree.item(item, "values"))
            if not selected_only or (values and values[0] == "✓"):
                rows.append(values)
        return rows

    def _populate_network(
        self,
        nodes: Sequence[str],
        pipes: Sequence[str],
        selected_pipes: Optional[Dict[str, str]] = None,
        selected_pressures: Optional[Dict[str, str]] = None,
    ) -> None:
        selected_pipes = selected_pipes or {}
        selected_pressures = selected_pressures or {}
        groups = self.group_combo["values"]
        default_group = self.bulk_group.get() or (groups[0] if groups else "")
        self._clear_tree(self.pipe_tree)
        for identifier in pipes:
            self.pipe_tree.insert("", "end", values=(
                "✓" if identifier in selected_pipes else "", identifier,
                selected_pipes.get(identifier, default_group)))
        self._clear_tree(self.pressure_tree)
        for identifier in nodes:
            self.pressure_tree.insert("", "end", values=(
                "✓" if identifier in selected_pressures else "", identifier,
                selected_pressures.get(identifier, "30.0")))

    def _show_catalog(self, rows: Sequence[Tuple[str, str, str, str]]) -> None:
        self._clear_tree(self.catalog_tree)
        groups = list(dict.fromkeys(row[0] for row in rows))
        self.group_combo.configure(values=groups)
        if groups and self.bulk_group.get() not in groups:
            self.bulk_group.set(groups[0])
        for row in rows:
            self.catalog_tree.insert("", "end", values=row)

    def _edit_tree_cell(self, tree: ttk.Treeview, event: tk.Event) -> None:
        item = tree.identify_row(event.y)
        column_name = tree.identify_column(event.x)
        if not item or not column_name:
            return
        column_index = int(column_name[1:]) - 1
        if column_index == 0:
            current = list(tree.item(item, "values"))
            current[0] = "" if current[0] == "✓" else "✓"
            tree.item(item, values=current)
            self.mark_dirty()
            return
        if column_index == 1:
            return
        bbox = tree.bbox(item, column_name)
        if not bbox:
            return
        x, y, width, height = bbox
        values = list(tree.item(item, "values"))
        entry = ttk.Entry(tree)
        entry.insert(0, values[column_index])
        entry.select_range(0, "end")
        entry.place(x=x, y=y, width=width, height=height)
        entry.focus_set()

        def finish(_event: Optional[tk.Event] = None) -> None:
            values[column_index] = entry.get().strip()
            tree.item(item, values=values)
            entry.destroy()
            self.mark_dirty()

        entry.bind("<Return>", finish)
        entry.bind("<FocusOut>", finish)
        entry.bind("<Escape>", lambda _event: entry.destroy())

    def _toggle_selected_event(self, tree: ttk.Treeview, _event: tk.Event) -> None:
        for item in tree.selection():
            values = list(tree.item(item, "values"))
            values[0] = "" if values[0] == "✓" else "✓"
            tree.item(item, values=values)
        if tree.selection():
            self.mark_dirty()

    def _set_use(self, tree: ttk.Treeview, enabled: bool) -> None:
        items = tree.selection() or tree.get_children()
        for item in items:
            values = list(tree.item(item, "values"))
            values[0] = "✓" if enabled else ""
            tree.item(item, values=values)
        if items:
            self.mark_dirty()

    def apply_group(self) -> None:
        group = self.bulk_group.get().strip()
        if not group:
            return
        for item in self.pipe_tree.selection() or self.pipe_tree.get_children():
            values = list(self.pipe_tree.item(item, "values"))
            values[2] = group
            self.pipe_tree.item(item, values=values)
        self.mark_dirty()

    def apply_pressure(self) -> None:
        value = self.bulk_pressure.get().strip()
        try:
            float(value)
        except ValueError:
            messagebox.showerror("Presión no válida", "Introduzca una presión numérica.")
            return
        for item in self.pressure_tree.selection() or self.pressure_tree.get_children():
            values = list(self.pressure_tree.item(item, "values"))
            values[2] = value
            self.pressure_tree.item(item, values=values)
        self.mark_dirty()

    def choose_inp(self) -> None:
        filename = filedialog.askopenfilename(filetypes=(("Modelo EPANET", "*.inp"), ("Todos", "*.*")))
        if not filename:
            return
        path = Path(filename)
        try:
            nodes, pipes = network_ids(path)
        except Exception as exc:
            messagebox.showerror("INP no válido", str(exc))
            return
        self.inp_path = path
        self.inp_text.set(str(path))
        self._populate_network(nodes, pipes)
        self.mark_dirty()

    def choose_catalog(self) -> None:
        filename = filedialog.askopenfilename(filetypes=(("Catálogo PPNO", "*.pnc"), ("Todos", "*.*")))
        if not filename:
            return
        try:
            rows = catalog_rows(Path(filename))
        except Exception as exc:
            messagebox.showerror("Catálogo no válido", str(exc))
            return
        self.catalog_path = Path(filename)
        self._show_catalog(rows)
        self.catalog_text.set(str(self.catalog_path))
        self.mark_dirty()

    # ------------------------------------------------------------------- files

    def confirm_discard(self) -> bool:
        if not self.dirty:
            return True
        answer = messagebox.askyesnocancel("Cambios sin guardar", "¿Desea guardar los cambios antes de continuar?")
        if answer is None:
            return False
        return self.save() if answer else True

    def new(self) -> None:
        if self.busy or not self.confirm_discard():
            return
        self.path = None
        self.source = TEMPLATE
        self._set_title_value(DEFAULT_TITLE)
        self.inp_path = None
        self.catalog_path = None
        self.inp_text.set("No seleccionado")
        self.catalog_text.set("No seleccionado")
        for variable in self.algorithms.values():
            variable.set(False)
        for tree in (self.pipe_tree, self.pressure_tree, self.catalog_tree):
            self._clear_tree(tree)
        self.group_combo.configure(values=())
        self.dirty = False
        self.invalidate()
        self.back_to_edit()
        self.status.set("Nuevo problema PPNO.")
        self._update_title()

    def open(self) -> None:
        if self.busy or not self.confirm_discard():
            return
        filename = filedialog.askopenfilename(filetypes=(("Proyecto PPNO", "*.pno"), ("Todos", "*.*")))
        if filename:
            self.load(Path(filename))

    def load(self, path: Path) -> bool:
        """Open a project. Everything is read and checked before the editor
        changes, so a failure leaves the current project as it was."""
        try:
            payload = project_payload(path)
            if payload["inp"] is None or not Path(payload["inp"]).is_file():
                raise ValueError(f"No se encuentra el modelo EPANET: {payload['inp'] or '[INP] vacío'}")
            if payload["catalog"] is None or not Path(payload["catalog"]).is_file():
                raise ValueError(f"No se encuentra el catálogo: {payload['catalog'] or '[PIPE_CATALOG] vacío'}")
            rows = catalog_rows(payload["catalog"])
            nodes, pipes = network_ids(payload["inp"])
        except Exception as exc:
            messagebox.showerror("No se pudo abrir el proyecto", str(exc))
            return False
        self.path = Path(path)
        self.source = str(payload["source"])
        self._set_title_value(str(payload["title"]))
        self.inp_path = payload["inp"]
        self.catalog_path = payload["catalog"]
        self.inp_text.set(str(self.inp_path))
        self.catalog_text.set(str(self.catalog_path))
        for name, variable in self.algorithms.items():
            variable.set(name in payload["algorithms"])
        self._show_catalog(rows)
        self._populate_network(nodes, pipes, dict(payload["pipes"]), dict(payload["pressures"]))
        self.dirty = False
        self.invalidate()
        self.back_to_edit()
        self.status.set(f"Proyecto cargado: {self.path}")
        self._update_title()
        return True

    def _collect(self, destination: Path) -> str:
        if self.inp_path is None or not self.inp_path.exists():
            raise ValueError("Seleccione un modelo EPANET .inp existente.")
        if self.catalog_path is None or not self.catalog_path.exists():
            raise ValueError("Seleccione un catálogo .pnc existente.")
        pipes = [(row[1], row[2]) for row in self._tree_values(self.pipe_tree, selected_only=True)]
        pressures = [(row[1], row[2]) for row in self._tree_values(self.pressure_tree, selected_only=True)]
        if not pipes:
            raise ValueError("Seleccione al menos una tubería para optimizar.")
        if not pressures:
            raise ValueError("Seleccione al menos un nudo con presión mínima.")
        for node, value in pressures:
            try:
                float(value)
            except ValueError:
                raise ValueError(f"Presión no válida en el nudo {node}: {value}") from None
        algorithms = [name for name in ALGORITHMS if self.algorithms[name].get()]
        title = self.title_value or DEFAULT_TITLE
        if any(line.strip().startswith("[") for line in title.splitlines()):
            raise ValueError("Ninguna línea del título puede empezar por '['.")
        return render_project(
            self.source,
            title,
            portable_reference(self.inp_path, destination),
            portable_reference(self.catalog_path, destination),
            algorithms,
            pipes,
            pressures,
        )

    def save(self) -> bool:
        if self.path is None:
            return self.save_as()
        return self._save_to(self.path)

    def _save_to(self, path: Path) -> bool:
        """Write the project to ``path``; only a successful write changes the editor state."""
        try:
            content = self._collect(path)
            save_text(path, content)
        except Exception as exc:
            messagebox.showerror("No se pudo guardar", str(exc))
            return False
        self.path = path
        self.source = content
        self.dirty = False
        self.invalidate()
        self.status.set(f"Guardado: {self.path}")
        self._update_title()
        return True

    def save_as(self) -> bool:
        filename = filedialog.asksaveasfilename(defaultextension=".pno", filetypes=(("Proyecto PPNO", "*.pno"),))
        if not filename:
            return False
        return self._save_to(Path(filename))

    def _fingerprint(self) -> str:
        return file_fingerprint([self.path, self.catalog_path, self.inp_path])

    # ------------------------------------------------------------------ engine

    @property
    def busy(self) -> bool:
        return self.engine is not None

    def _start_engine(self, mode: str, arguments: Sequence[str]) -> bool:
        assert self.path is not None
        self.engine_mode = mode
        self.finished_event = None
        self.run_id = None
        try:
            self.engine = EngineProcess(engine_command(*arguments), self.events, cwd=self.path.parent)
        except Exception as exc:
            self.engine = None
            self.engine_mode = None
            self.progress_text.set("")
            self.cancel_button.configure(state="disabled")
            self.back_button.configure(state="normal")
            self.run_button.configure(state="normal" if self.validated_fingerprint else "disabled")
            if mode == "solve":
                self.cost_text.set("Optimización sin resultado")
            self.status.set("No se pudo iniciar el motor PPNO.")
            messagebox.showerror("No se pudo iniciar el motor", str(exc))
            return False
        self.root.after(100, self._poll_events)
        return True

    def validate(self) -> None:
        if self.busy:
            return
        if self.dirty or self.path is None:
            if not self.save():
                return
        assert self.path is not None
        try:
            self.run_dir = run_directory(self.path)
        except OSError as exc:
            messagebox.showerror("No se pudo preparar la validación", str(exc))
            return
        # The editor's validation_path is set only once this validation succeeds:
        # an edit made meanwhile invalidates the editor, not the running process.
        self._pending_validation = self.run_dir / "validation.json"
        self._fingerprint_before = self._fingerprint()
        self.status.set("Validando con el motor PPNO…")
        self._clear_log()
        self._start_engine("validate", ["validate", str(self.path), "--output", str(self._pending_validation)])

    def optimize(self) -> None:
        if self.busy or self.path is None or self.validation_path is None:
            return
        if self.dirty or self.validated_fingerprint != self._fingerprint():
            self.invalidate()
            messagebox.showwarning(
                "Validación caducada", "El proyecto, el INP o el catálogo han cambiado. Valide de nuevo."
            )
            return
        # Every calculation gets its own folder, even when the validation is reused,
        # so a result from an earlier run can never be read as the current one.
        try:
            self.run_dir = run_directory(self.path)
        except OSError as exc:
            messagebox.showerror("No se pudo preparar la ejecución", str(exc))
            return
        self.results_path = self.run_dir / "results.json"
        self.run_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.back_button.configure(state="disabled")
        self._clear_log()
        for tree in (self.summary_tree, self.solution_tree, self.nodes_tree):
            self._clear_tree(tree)
        self.cost_text.set("Optimizando…")
        self.progress_text.set("Iniciando…")
        self.status.set("Optimización en curso. La interfaz seguirá respondiendo.")
        self.notebook.select(self.run_tab)
        self._start_engine("solve", [
            "solve", str(self.path), "--validation", str(self.validation_path),
            "--output", str(self.results_path), "--progress", "jsonl", "--stdin-control",
            "--export-scn", str(self.run_dir),
        ])

    def cancel(self) -> None:
        if self.engine is None or self.engine_mode != "solve":
            return
        self.engine.cancel()
        self.cancel_button.configure(state="disabled")
        self.status.set("Cancelando: el motor se detendrá en la próxima evaluación…")
        engine = self.engine
        self.root.after(CANCEL_GRACE_MS, lambda: self._force_stop(engine))

    def _force_stop(self, engine: EngineProcess) -> None:
        if self.engine is engine and engine.running:
            self._append_log("El motor no respondió a la cancelación; se detiene el proceso.")
            engine.kill()

    def _poll_events(self) -> None:
        exit_code: Optional[int] = None
        for _ in range(500):
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(str(payload))
            elif kind == "invalid_event":
                self._append_log(f"Evento no válido del motor: {payload}")
            elif kind == "event":
                self._handle_event(payload)
            elif kind == "exit":
                exit_code = int(payload)
        if exit_code is None:
            self.root.after(100, self._poll_events)
            return
        mode = self.engine_mode
        self.engine = None
        self.engine_mode = None
        self.cancel_button.configure(state="disabled")
        self.back_button.configure(state="normal")
        if mode == "validate":
            self._validation_finished(exit_code)
        else:
            self._solve_finished(exit_code)

    def _handle_event(self, event: Dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "started" and self.run_id is None:
            self.run_id = str(event.get("run_id") or "") or None
        if not self.run_id or event.get("run_id") != self.run_id:
            self._append_log(f"Evento ignorado de otra ejecución: {kind}")
            return
        if kind == "stage_started":
            stage = STAGES.get(str(event.get("stage")), str(event.get("stage")))
            self.progress_text.set(f"{stage} · {event.get('algorithm')} (intento {event.get('attempt', 1)})")
            self._append_log(f"--- {stage}: {event.get('algorithm')} ---")
        elif kind == "progress":
            stage = STAGES.get(str(event.get("stage")), str(event.get("stage")))
            best = event.get("best_cost")
            self.progress_text.set(
                f"{stage} · {event.get('algorithm')} · {int(event.get('evaluations', 0)):,} simulaciones"
                f" · mejor coste {money(best)}"
            )
        elif kind == "improvement":
            self.cost_text.set(f"Mejor coste provisional: {money(event.get('cost'))}")
        elif kind == "finished":
            self.finished_event = event

    def _validation_finished(self, exit_code: int) -> None:
        try:
            assert self._pending_validation is not None
            document = load_json(self._pending_validation)
            if document.get("contract") != VALIDATION_CONTRACT:
                raise ValueError("El archivo no es un documento de validación de PPNO.")
            if (document.get("status") == "valid") != (exit_code == 0):
                raise ValueError(f"El estado {document.get('status')!r} no coincide con el código {exit_code}.")
        except Exception as exc:
            self.invalidate()
            self.status.set("La validación no se pudo completar.")
            messagebox.showerror(
                "Validación fallida",
                f"El motor terminó con código {exit_code} sin un documento de validación legible.\n{exc}",
            )
            return
        issues = document.get("issues", [])
        if document.get("status") != "valid" or exit_code != 0:
            self.invalidate()
            self.status.set("El problema contiene errores.")
            text = "\n".join(format_issue(issue) for issue in issues[:30]) or f"Código de salida {exit_code}"
            messagebox.showerror("Validación fallida", text)
            return
        if self.dirty or self._fingerprint() != self._fingerprint_before:
            self.invalidate()
            messagebox.showwarning(
                "Validación caducada", "El proyecto o sus archivos cambiaron durante la validación. Valide de nuevo."
            )
            return
        self.validation_path = self._pending_validation
        self.validated_fingerprint = self._fingerprint_before
        self._show_results_mode()
        self.run_button.configure(state="normal")
        summary = document.get("summary", {})
        warnings = [format_issue(issue) for issue in issues if issue.get("severity") == "warning"]
        self.status.set("Problema validado. Ya puede iniciar la optimización.")
        message = (
            f"El problema PPNO es válido.\n\nTuberías: {summary.get('pipes')}  ·  "
            f"Nudos: {summary.get('nodes')}  ·  Algoritmos: {', '.join(summary.get('algorithms') or []) or 'solo etapa 1'}"
        )
        if warnings:
            message += "\n\n" + "\n".join(warnings[:10])
        messagebox.showinfo("Validación", message)

    def _solve_finished(self, exit_code: int) -> None:
        self.progress_text.set("")
        self.run_button.configure(state="normal" if self.validated_fingerprint else "disabled")
        document: Optional[Dict[str, Any]] = None
        try:
            assert self.results_path is not None
            document = load_json(self.results_path)
            problem = check_results(document, exit_code, self.run_id, self.finished_event)
        except Exception as exc:
            problem = f"No se pudo leer el resultado: {exc}"
        if document is None or problem is not None:
            self.cost_text.set("Optimización sin resultado")
            self.status.set(EXIT_MESSAGES.get(exit_code, f"El motor terminó con código {exit_code}."))
            self._append_log(f"Resultado descartado: {problem}")
            messagebox.showerror(
                "Error de optimización",
                f"{EXIT_MESSAGES.get(exit_code, 'Error')}\n{problem}\n\n"
                "Los resultados anteriores se conservan en sus carpetas, pero no se muestran.",
            )
            return
        self._show_document(document)
        status = document.get("status")
        self.status.set(EXIT_MESSAGES.get(exit_code, str(status)))
        if status not in ("success", "cancelled"):
            details = "\n".join(format_issue(i) for i in document.get("diagnostics", []) if i.get("severity") == "error")
            messagebox.showerror("Optimización sin solución", (document.get("message") or "") + "\n" + details[:2000])

    def _show_document(self, document: Dict[str, Any]) -> None:
        for attempt in document.get("attempts", []):
            self.summary_tree.insert("", "end", values=(
                attempt["algorithm"], attempt["attempt"], "Sí" if attempt["success"] else "No",
                f"{attempt['time_s']:.2f}", attempt["simulations"], money(attempt.get("cost")),
            ))
        solution = document.get("solution")
        if not solution:
            self.cost_text.set("Optimización sin resultado")
            return
        for row in solution["pipes"]:
            self.solution_tree.insert("", "end", values=(
                row["pipe"], row["group"], f"{row['diameter']:.4f}", f"{row['roughness']:.6f}",
                f"{row['length']:.2f}", f"{row['unit_price']:.2f}", f"{row['cost']:,.2f}",
            ))
        verification = document.get("verification") or {}
        for node in verification.get("nodes", []):
            self.nodes_tree.insert("", "end", values=(
                node["node"], f"{node['min_pressure']:.2f}", f"{node['min_computed_pressure']:.2f}",
                f"{-node['deficit']:.3f}",
            ))
        prefix = "Coste total" if document.get("status") == "success" else "Mejor coste hasta la cancelación"
        self.cost_text.set(
            f"{prefix}: {money(solution['cost'])}   |   Mejor origen: {solution['best_algorithm']}"
            f"   |   Simulaciones: {document.get('simulations', 0):,}"
        )
        self.notebook.select(self.result_tab)

    # ------------------------------------------------------------------- modes

    def _show_results_mode(self) -> None:
        self.edit_toolbar.pack_forget()
        self.result_toolbar.pack(fill="x", before=self.notebook)
        for tab in self.edit_tabs:
            self.notebook.tab(tab, state="hidden")
        self.notebook.tab(self.run_tab, state="normal")
        self.notebook.tab(self.result_tab, state="normal")
        self.notebook.select(self.run_tab)

    def back_to_edit(self, initial: bool = False) -> None:
        if self.busy and self.engine_mode == "solve":
            return
        self.result_toolbar.pack_forget()
        if not initial:
            self.edit_toolbar.pack(fill="x", before=self.notebook)
        for tab in getattr(self, "edit_tabs", []):
            self.notebook.tab(tab, state="normal")
        if hasattr(self, "run_tab"):
            self.notebook.tab(self.run_tab, state="hidden")
            self.notebook.tab(self.result_tab, state="hidden")
        if getattr(self, "edit_tabs", []):
            self.notebook.select(self.edit_tabs[0])

    def _clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _append_log(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def close(self) -> None:
        if self.engine is not None:
            if not messagebox.askyesno("Optimización en curso", "¿Cancelar la ejecución y cerrar la interfaz?"):
                return
            self.engine.cancel()
            self.engine.kill()
        elif not self.confirm_discard():
            return
        self.root.destroy()


def main() -> None:
    """Start the PPNO GUI."""
    try:
        configure_logging("ppno_ui", paths_for("ppno").ensure().logs)
    except OSError as exc:
        logger.warning("Persistent logging is unavailable: %s", exc)
    root = tk.Tk()
    editor = ProjectEditor(root)
    if len(sys.argv) > 1 and sys.argv[1].lower().endswith(".pno"):
        editor.load(Path(sys.argv[1]))
    root.mainloop()


if __name__ == "__main__":
    main()
