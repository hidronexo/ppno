"""Read and structurally validate PPNO project (.pno) and catalog (.pnc) files.

This module has no hydraulic or UI dependencies. It turns text files into plain
data objects and reports problems as structured :class:`Issue` records, so the
same diagnostics can be shown in a terminal, serialized to JSON or displayed by
a separate GUI process.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union

PROJECT_SUFFIX = ".pno"
CATALOG_SUFFIX = ".pnc"
ENCODINGS = ("utf-8-sig", "cp1252")
KNOWN_SECTIONS = ("TITLE", "INP", "OPTIONS", "PIPE_CATALOG", "PIPES", "PRESSURES")
OBSOLETE_SECTIONS = ("PROJECT", "END")
OBSOLETE_OPTION_KEYS = {"ALGORITHM", "ALGORITHMS"}

Section = List[Tuple[int, str]]
PathLike = Union[str, Path]


@dataclass(frozen=True)
class Issue:
    """A located validation error or warning."""

    severity: str  # "error" or "warning"
    code: str
    message: str
    file: Optional[str] = None
    section: Optional[str] = None
    line: Optional[int] = None
    entity: Optional[str] = None

    @property
    def is_error(self) -> bool:
        return self.severity == "error"

    def to_dict(self) -> Dict[str, object]:
        return {key: value for key, value in self.__dict__.items() if value is not None}

    def __str__(self) -> str:
        where = ":".join(str(part) for part in (self.file, self.line) if part is not None)
        parts = [where, f"[{self.section}]" if self.section else "", self.message]
        return " ".join(part for part in parts if part)


class ProjectError(ValueError):
    """Raised when project files contain errors."""

    def __init__(self, issues: Sequence[Issue]):
        self.issues = list(issues)
        super().__init__("\n".join(str(issue) for issue in self.issues if issue.is_error))


@dataclass(frozen=True)
class CatalogEntry:
    group: str
    diameter: float
    roughness: float
    price: float
    line: int


@dataclass(frozen=True)
class PipeSpec:
    pipe_id: str
    group: str
    line: int


@dataclass(frozen=True)
class PressureSpec:
    node_id: str
    min_pressure: float
    line: int


@dataclass
class Project:
    """Interface-independent description of a PPNO optimization problem."""

    path: Path
    name: str
    title: str
    inp_path: Path
    catalog_path: Path
    algorithms: List[str]
    pipes: List[PipeSpec]
    pressures: List[PressureSpec]
    catalog: Dict[str, List[CatalogEntry]] = field(default_factory=dict)
    # Bytes of the inputs as read for this run, and the EPANET working copy of
    # the INP made from them (see InputSnapshot).
    inputs: Optional["InputSnapshot"] = None
    work_inp_path: Optional[Path] = None

    def input_files(self) -> Dict[str, Path]:
        return {"project": self.path, "catalog": self.catalog_path, "inp": self.inp_path}

    @property
    def epanet_inp_path(self) -> Path:
        """The INP file EPANET must open: the working copy when there is one."""
        return self.work_inp_path or self.inp_path


# --------------------------------------------------------------------------- text


def read_text(path: PathLike) -> str:
    """Read and decode a text input (see :func:`decode_text`)."""
    return decode_text(Path(path).read_bytes())


def decode_text(raw: bytes) -> str:
    """Decode a text input with BOM-aware UTF-8, UTF-16 and CP1252 fallbacks.

    Latin-1 is the final fallback because it never fails to decode.
    """
    # UTF-16 is assumed only with a BOM or NUL bytes: almost any byte string
    # decodes as UTF-16, which would silently garble CP1252 text.
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if b"\x00" in raw:
        return raw.decode("utf-16-le", "replace")
    for encoding in ENCODINGS:
        try:
            return raw.decode(encoding)
        except UnicodeError:
            continue
    return raw.decode("latin-1")


def strip_comment(line: str) -> str:
    """Remove a ';' comment and surrounding whitespace."""
    return line.split(";", 1)[0].strip()


def tokenize(content: str) -> Tuple[str, ...]:
    """Split a data line on whitespace or commas."""
    return tuple(token for token in re.split(r"[\s,]+", content) if token)


def parse_sections(text: str) -> Tuple[Dict[str, Section], List[Tuple[int, str]]]:
    """Return data lines grouped by upper-case section name.

    ``[TITLE]`` lines are free text kept verbatim (only trimmed), so they may
    contain ``;``. Other lines lose their ``;`` comments. An obsolete ``[END]``
    header is recorded and stops reading. The second item lists
    data lines that appear before the first section header.
    """
    sections: Dict[str, Section] = {}
    orphans: List[Tuple[int, str]] = []
    current: Optional[str] = None
    for number, raw in enumerate(text.splitlines(), 1):
        data = strip_comment(raw)
        if data.startswith("[") and data.endswith("]"):
            current = data.strip("[] ").upper()
            sections.setdefault(current, [])
            if current == "END":  # obsolete terminator: the old format ignored the rest
                break
            continue
        if current == "TITLE":
            data = raw.strip()
        if not data:
            continue
        if current is None:
            orphans.append((number, data))
        else:
            sections[current].append((number, data))
    return sections, orphans


def sha256_file(path: PathLike) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 16), b""):
            digest.update(block)
    return digest.hexdigest()


class InputSnapshot:
    """The bytes of every input file, read once per run.

    Parsing, SHA-256 fingerprints and the EPANET working copy all use these
    bytes, so one run never mixes two versions of a file. Paths stay the
    original ones, which are reported as the provenance of each input.
    """

    def __init__(self) -> None:
        self._data: Dict[Path, bytes] = {}

    def read_bytes(self, path: PathLike) -> bytes:
        key = Path(path).resolve()
        if key not in self._data:
            self._data[key] = key.read_bytes()
        return self._data[key]

    def read_text(self, path: PathLike) -> str:
        return decode_text(self.read_bytes(path))

    def sha256(self, path: PathLike) -> str:
        return hashlib.sha256(self.read_bytes(path)).hexdigest()

    def changed(self) -> List[Path]:
        """Captured files whose content on disk no longer matches the snapshot."""
        result = []
        for path, data in self._data.items():
            try:
                if path.read_bytes() != data:
                    result.append(path)
            except OSError:
                result.append(path)
        return result

    def write_copy(self, path: PathLike, folder: PathLike) -> Path:
        """Write the captured bytes of ``path`` into ``folder``; return the copy."""
        target = Path(folder) / Path(path).name
        target.write_bytes(self.read_bytes(path))
        return target


def resolve_reference(reference: str, project_path: Path) -> Path:
    """Resolve a file reference from a project.

    Absolute paths are used as written. Relative paths are tried against the
    project folder first, then the current working directory (kept for
    compatibility), and finally by file name inside the project folder.
    """
    candidate = Path(reference.strip().strip("\"'"))
    if candidate.is_absolute():
        return candidate
    base = project_path.resolve().parent
    choices = (base / candidate, Path.cwd() / candidate, base / candidate.name)
    return next((path for path in choices if path.exists()), choices[0])


# ------------------------------------------------------------------------ catalog


def read_catalog(path: PathLike, snapshot: Optional[InputSnapshot] = None
                 ) -> Tuple[Dict[str, List[CatalogEntry]], List[Issue]]:
    """Read a ``.pnc`` catalog: exactly four columns per row.

    Groups keep file order; diameters must increase strictly within a group.
    """
    path = Path(path)
    name = str(path)
    issues: List[Issue] = []
    groups: Dict[str, List[CatalogEntry]] = {}

    def error(code: str, message: str, line: int, entity: Optional[str] = None) -> None:
        issues.append(Issue("error", code, message, name, None, line, entity))

    try:
        text = (snapshot or InputSnapshot()).read_text(path)
    except OSError as exc:
        issues.append(Issue("error", "file_unreadable", f"Cannot read the catalog: {exc}", name))
        return groups, issues
    for number, raw in enumerate(text.splitlines(), 1):
        data = strip_comment(raw)
        if not data:
            continue
        if data.startswith("["):
            error("catalog_section_header", "Catalog files must not contain section headers", number)
            continue
        tokens = tokenize(data)
        if len(tokens) != 4:
            error(
                "catalog_columns",
                f"Expected 'GROUP DIAMETER ROUGHNESS PRICE' (4 columns), found {len(tokens)}",
                number,
            )
            continue
        try:
            diameter, roughness, price = (float(value) for value in tokens[1:])
        except ValueError:
            error("catalog_number", "Diameter, roughness and price must be numbers", number, tokens[0])
            continue
        if not all(math.isfinite(value) for value in (diameter, roughness, price)):
            error("catalog_number", "Catalog values must be finite", number, tokens[0])
            continue
        if diameter <= 0 or roughness <= 0 or price < 0:
            error(
                "catalog_range",
                "Diameter and roughness must be positive and price non-negative",
                number,
                tokens[0],
            )
            continue
        groups.setdefault(tokens[0], []).append(
            CatalogEntry(tokens[0], diameter, roughness, price, number)
        )

    for group, entries in groups.items():
        for previous, entry in zip(entries, entries[1:], strict=False):
            if entry.diameter <= previous.diameter:
                error(
                    "catalog_order",
                    f"Diameter must be strictly increasing in group '{group}'",
                    entry.line,
                    group,
                )
            elif entry.price <= previous.price:
                issues.append(
                    Issue(
                        "warning",
                        "catalog_price_order",
                        f"Price {entry.price:g} is not greater than {previous.price:g} "
                        f"for a larger diameter in group '{group}'",
                        name,
                        None,
                        entry.line,
                        group,
                    )
                )
    if not groups and not any(issue.is_error for issue in issues):
        issues.append(Issue("error", "catalog_empty", "The catalog has no entries", name))
    return groups, issues


# ------------------------------------------------------------------------ project


def load_project(path: PathLike, algorithm_names: Sequence[str] = (),
                 snapshot: Optional[InputSnapshot] = None) -> Tuple[Optional[Project], List[Issue]]:
    """Read a ``.pno`` project and its catalog and check their structure.

    Hydraulic consistency (IDs present in the INP model) is checked separately
    by :mod:`ppno.hydraulic`. ``algorithm_names`` lists the accepted
    ``[OPTIONS]`` algorithm names; an empty sequence skips that check.
    Every input (project, catalog and INP) is read once into ``snapshot``;
    a file that changes while the inputs are captured is an error.

    Returns the project (``None`` if errors prevent building it) and all issues.
    """
    snapshot = snapshot if snapshot is not None else InputSnapshot()
    path = Path(path)
    name = str(path)
    issues: List[Issue] = []

    def error(code: str, message: str, section: Optional[str] = None,
              line: Optional[int] = None, entity: Optional[str] = None) -> None:
        issues.append(Issue("error", code, message, name, section, line, entity))

    def warning(code: str, message: str, section: Optional[str] = None,
                line: Optional[int] = None, entity: Optional[str] = None) -> None:
        issues.append(Issue("warning", code, message, name, section, line, entity))

    if path.suffix.lower() != PROJECT_SUFFIX:
        error("project_suffix", f"PPNO project files must use {PROJECT_SUFFIX}")
        return None, issues
    if not path.is_file():
        error("file_not_found", "Project file not found")
        return None, issues

    try:
        sections, orphans = parse_sections(snapshot.read_text(path))
    except OSError as exc:
        error("file_unreadable", f"Cannot read the project file: {exc}")
        return None, issues
    for line, _ in orphans:
        error("orphan_line", "Data line outside any section", line=line)
    for section in sections:
        if section in OBSOLETE_SECTIONS:
            warning("obsolete_section", f"Section [{section}] is no longer used and is ignored", section)
        elif section not in KNOWN_SECTIONS:
            warning("unknown_section", f"Section [{section}] is ignored", section)

    # [TITLE]: free text; the first line names the problem.
    title_lines = [data for _, data in sections.get("TITLE", [])]
    title = "\n".join(title_lines)

    # [INP] and [PIPE_CATALOG]
    def single_file(section: str, suffix: str) -> Optional[Path]:
        rows = sections.get(section, [])
        if not rows:
            error("missing_section", f"Mandatory section [{section}] is missing or empty", section)
            return None
        for line, _ in rows[1:]:
            error("multiple_files", f"[{section}] accepts exactly one file path", section, line)
        line, raw = rows[0]
        resolved = resolve_reference(raw, path)
        if resolved.suffix.lower() != suffix:
            error("file_suffix", f"[{section}] file must use {suffix}: {raw}", section, line)
            return None
        if not resolved.is_file():
            error("file_not_found", f"File not found: {raw}", section, line)
            return None
        try:
            snapshot.read_bytes(resolved)
        except OSError as exc:
            error("file_unreadable", f"Cannot read {raw}: {exc}", section, line)
            return None
        return resolved

    inp_path = single_file("INP", ".inp")
    catalog_path = single_file("PIPE_CATALOG", CATALOG_SUFFIX)

    # [OPTIONS]
    accepted = {value.upper() for value in algorithm_names}
    algorithms: List[str] = []
    for line, data in sections.get("OPTIONS", []):
        words = list(tokenize(data.replace("=", " ")))
        if words and words[0].upper() in OBSOLETE_OPTION_KEYS:
            warning("obsolete_option", f"'{words[0]}' is no longer needed; list the algorithms only",
                    "OPTIONS", line)
            words = words[1:]
        for word in words:
            upper = word.upper()
            if accepted and upper not in accepted:
                error("unknown_algorithm", f"Unknown algorithm '{word}'", "OPTIONS", line, word)
            elif upper not in algorithms:
                algorithms.append(upper)

    # Catalog
    catalog: Dict[str, List[CatalogEntry]] = {}
    if catalog_path is not None:
        catalog, catalog_issues = read_catalog(catalog_path, snapshot)
        issues.extend(catalog_issues)

    # [PIPES]
    pipes: List[PipeSpec] = []
    seen_pipes: Dict[str, int] = {}
    for line, data in sections.get("PIPES", []):
        tokens = tokenize(data)
        if len(tokens) != 2:
            error("pipe_syntax", "Expected 'PIPE_ID GROUP'", "PIPES", line)
            continue
        pipe_id, group = tokens
        if pipe_id in seen_pipes:
            error("duplicate_pipe", f"Pipe '{pipe_id}' already listed on line {seen_pipes[pipe_id]}",
                  "PIPES", line, pipe_id)
            continue
        seen_pipes[pipe_id] = line
        if catalog_path is not None and catalog and group not in catalog:
            error("unknown_group", f"Pipe-size group '{group}' is not defined in the catalog",
                  "PIPES", line, group)
        pipes.append(PipeSpec(pipe_id, group, line))
    if not pipes and not any(i.section == "PIPES" for i in issues):
        error("missing_section", "Section [PIPES] must list at least one pipe", "PIPES")

    # [PRESSURES]
    pressures: List[PressureSpec] = []
    seen_nodes: Dict[str, int] = {}
    for line, data in sections.get("PRESSURES", []):
        tokens = tokenize(data)
        if len(tokens) != 2:
            error("pressure_syntax", "Expected 'NODE_ID MIN_PRESSURE'", "PRESSURES", line)
            continue
        node_id, raw_value = tokens
        try:
            minimum = float(raw_value)
        except ValueError:
            error("pressure_number", f"Invalid pressure value '{raw_value}'", "PRESSURES", line, node_id)
            continue
        if not math.isfinite(minimum):
            error("pressure_number", "Pressure must be finite", "PRESSURES", line, node_id)
            continue
        if node_id in seen_nodes:
            error("duplicate_node", f"Node '{node_id}' already listed on line {seen_nodes[node_id]}",
                  "PRESSURES", line, node_id)
            continue
        seen_nodes[node_id] = line
        pressures.append(PressureSpec(node_id, minimum, line))
    if not pressures and not any(i.section == "PRESSURES" for i in issues):
        error("missing_section", "Section [PRESSURES] must list at least one node", "PRESSURES")

    for changed in snapshot.changed():
        issues.append(Issue("error", "input_changed",
                            "The file changed while the inputs were being read; run again",
                            str(changed)))

    if any(issue.is_error for issue in issues) or inp_path is None or catalog_path is None:
        return None, issues
    used = {pipe.group for pipe in pipes}
    project = Project(
        path=path.resolve(),
        name=title_lines[0] if title_lines else path.stem,
        title=title,
        inp_path=inp_path.resolve(),
        catalog_path=catalog_path.resolve(),
        algorithms=algorithms,
        pipes=pipes,
        pressures=pressures,
        catalog={group: entries for group, entries in catalog.items() if group in used},
        inputs=snapshot,
    )
    return project, issues
