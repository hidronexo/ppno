"""Command-line interface of the PPNO engine.

Commands::

    ppno validate PROJECT.pno [--output validation.json]
    ppno solve PROJECT.pno [--validation validation.json] [--output results.json]
                           [--progress jsonl] [--stdin-control]

See the "Engine Contract" section of README.md for the file contracts, events
and exit codes. With ``--progress jsonl`` stdout carries only JSON Lines
events; logs always go to stderr.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any, Callable, Dict, List, NoReturn, Optional, Sequence, TextIO, Tuple

import numpy as np

from . import __version__, solvers
from .hydraulic import HydraulicError, HydraulicModel
from .optimizer import OptimizationResult, Optimizer, OptimizerSettings
from .project import InputSnapshot, Issue, Project, load_project
from .solvers import SolverSettings

logger = logging.getLogger("ppno.cli")

CONTRACT_VERSION = "1.1"
VALIDATION_CONTRACT = "ppno.validation"
RESULTS_CONTRACT = "ppno.results"
EVENT_CONTRACT = "ppno.events"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_INVALID = 3
EXIT_INFEASIBLE = 4
EXIT_CANCELLED = 5
EXIT_CODES = {
    "success": EXIT_OK,
    "error": EXIT_ERROR,
    "invalid": EXIT_INVALID,
    "infeasible": EXIT_INFEASIBLE,
    "cancelled": EXIT_CANCELLED,
}


# ---------------------------------------------------------------- utilities


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def json_safe(value: Any) -> Any:
    """Convert to JSON-native types; non-finite floats become ``None``."""
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, np.ndarray):
        return [json_safe(v) for v in value.tolist()]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, Path):
        return str(value)
    return value


def dumps(data: Dict[str, Any], indent: Optional[int] = 2) -> str:
    return json.dumps(json_safe(data), indent=indent, ensure_ascii=False, allow_nan=False)


def write_json(path: Path, data: Dict[str, Any]) -> None:
    """Write ``data`` atomically (temporary file, fsync, replace)."""
    from hidronexo_runtime import atomic_write_text

    atomic_write_text(Path(path), dumps(data) + "\n")


def configure_logging(level: str) -> None:
    """Send engine logs to stderr and, if possible, to the persistent log file."""
    root = logging.getLogger()
    for existing in [h for h in root.handlers if getattr(h, "ppno_cli", False)]:
        root.removeHandler(existing)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    handler.ppno_cli = True  # type: ignore[attr-defined]
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper()))
    try:
        import entoolkit  # noqa: F401  (its import resets the "entoolkit" logger level)
    except ImportError:
        pass
    logging.getLogger("entoolkit").setLevel(logging.WARNING)
    try:
        from hidronexo_runtime import configure_logging as persistent
        from hidronexo_runtime import paths_for

        persistent("ppno", paths_for("ppno").ensure().logs)
    except Exception as exc:  # logging must never stop a calculation
        logger.debug("Persistent logging unavailable: %s", exc)


class EventWriter:
    """Serialize engine notifications as JSON Lines on a stream."""

    def __init__(self, stream: Optional[TextIO], run_id: str):
        self.stream = stream
        self.run_id = run_id
        self.start = perf_counter()
        self.lock = threading.Lock()

    def __call__(self, kind: str, **data: Any) -> None:
        if self.stream is None:
            return
        # The envelope wins over event data: elapsed_s is always total run time.
        event = {
            "contract": EVENT_CONTRACT,
            "contract_version": CONTRACT_VERSION,
            "run_id": self.run_id,
            "type": kind,
            "time": utc_now(),
            "elapsed_s": round(perf_counter() - self.start, 3),
        }
        event.update((key, value) for key, value in data.items() if key not in event)
        with self.lock:
            self.stream.write(dumps(event, indent=None) + "\n")
            self.stream.flush()


class CancelFlag:
    """Cooperative cancellation requested through stdin or Ctrl+C."""

    def __init__(self) -> None:
        self.event = threading.Event()

    def __call__(self) -> bool:
        return self.event.is_set()

    def listen(self, stream: TextIO) -> None:
        """Watch ``stream`` for a line ``cancel`` (or end of input)."""

        def reader() -> None:
            for line in stream:
                if line.strip().lower() == "cancel":
                    break
            # EOF also cancels: the controlling process has gone away.
            self.event.set()

        threading.Thread(target=reader, name="ppno-stdin", daemon=True).start()


# --------------------------------------------------------------- validation


def settings_from_args(args: argparse.Namespace) -> OptimizerSettings:
    solver = SolverSettings(seed=args.seed)
    if args.max_time is not None:
        solver.max_time = args.max_time
    settings = OptimizerSettings(solver=solver)
    if args.retries is not None:
        settings.max_retries = args.retries
    return settings


def configuration(project: Optional[Project], settings: OptimizerSettings) -> Dict[str, Any]:
    return {
        "algorithms": list(project.algorithms) if project else [],
        "settings": settings.to_dict(),
    }


def fingerprint(project_path: Path, project: Optional[Project], config: Dict[str, Any],
                snapshot: InputSnapshot) -> Dict[str, Any]:
    """SHA-256 of every input, computed on the bytes this run used, and of the configuration.

    ``path`` is the original location of each input (its provenance).
    """
    files: Dict[str, Path] = project.input_files() if project else {"project": project_path}

    def digest(path: Path) -> Optional[str]:
        try:
            return snapshot.sha256(path)
        except OSError:
            return None

    inputs = {role: {"path": str(path), "sha256": digest(path)} for role, path in files.items()}
    config_hash = _sha256_text(dumps(config, indent=None))
    return {"inputs": inputs, "configuration_sha256": config_hash}


def _sha256_text(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_project(path: Path, settings: OptimizerSettings,
                     workdir: Path) -> Tuple[Dict[str, Any], Optional[Project]]:
    """Structural and hydraulic validation.

    Every input is read once; EPANET opens a working copy of the INP written
    in ``workdir`` from those bytes. Returns the validation document and, when
    it is valid, the project ready to be optimized with the same inputs.
    """
    issues: List[Issue] = []
    snapshot = InputSnapshot()
    project, parse_issues = load_project(path, solvers.ALGORITHMS, snapshot)
    issues.extend(parse_issues)
    summary: Dict[str, Any] = {}
    if project is not None:
        try:
            project.work_inp_path = snapshot.write_copy(project.inp_path, workdir)
        except OSError as exc:
            issues.append(Issue("error", "work_copy", f"Cannot create the working copy of the INP: {exc}",
                                str(project.inp_path), "INP"))
            project = None
    if project is not None:
        for name in project.algorithms:
            reason = solvers.availability(name)
            if reason:
                issues.append(Issue("error", "algorithm_unavailable", reason, str(project.path),
                                    "OPTIONS", None, name))
        try:
            with HydraulicModel(project) as model:
                issues.extend(model.issues)
                if model.valid:
                    sizes = model.ubound.astype(float) + 1
                    min_cost, max_cost = model.cost_bounds()
                    summary = {
                        "pipes": model.dimension,
                        "nodes": len(project.pressures),
                        "groups": len(project.catalog),
                        "catalog_entries": sum(len(v) for v in project.catalog.values()),
                        "algorithms": project.algorithms,
                        "search_space_log10": float(np.log10(sizes).sum()),
                        "min_cost": min_cost,
                        "max_cost": max_cost,
                    }
        except HydraulicError as exc:
            issues.append(Issue("error", "epanet_open", str(exc), str(project.inp_path), "INP"))
    valid = project is not None and not any(issue.is_error for issue in issues)
    config = configuration(project, settings)
    document = {
        "contract": VALIDATION_CONTRACT,
        "contract_version": CONTRACT_VERSION,
        "engine_version": __version__,
        "created_at": utc_now(),
        "status": "valid" if valid else "invalid",
        "project": {"path": str(Path(path).resolve()), "name": project.name if project else None,
                    "title": project.title if project else None},
        **fingerprint(Path(path).resolve(), project, config, snapshot),
        "configuration": config,
        "summary": summary,
        "issues": [issue.to_dict() for issue in issues],
    }
    return document, project if valid else None


def compare_validation(previous: Any, current: Dict[str, Any]) -> List[Issue]:
    """Return issues if a previous validation is malformed or does not match the current inputs."""
    issues: List[Issue] = []

    def mismatch(message: str) -> None:
        issues.append(Issue("error", "validation_mismatch", message))

    if not isinstance(previous, dict):
        mismatch("The validation file must contain a JSON object")
        return issues
    if previous.get("contract") != VALIDATION_CONTRACT:
        mismatch("The validation file is not a PPNO validation document")
        return issues
    version = previous.get("contract_version")
    if not isinstance(version, str) or version.split(".")[0] != CONTRACT_VERSION.split(".")[0]:
        mismatch(f"Incompatible validation contract version {version!r}")
        return issues
    if previous.get("engine_version") != __version__:
        mismatch(f"Validation made with engine {previous.get('engine_version')}, running {__version__}")
    if previous.get("status") != "valid":
        mismatch("The previous validation was not successful")
    old_inputs = previous.get("inputs")
    if not isinstance(old_inputs, dict):
        mismatch("The validation file has no valid 'inputs' section")
    else:
        for role, data in current["inputs"].items():
            old = old_inputs.get(role)
            old_hash = old.get("sha256") if isinstance(old, dict) else None
            if not isinstance(old_hash, str) or not old_hash:
                mismatch(f"The validation file has no fingerprint for the {role} file")
            elif old_hash != data["sha256"]:
                mismatch(f"The {role} file changed after validation: {data['path']}")
    old_config = previous.get("configuration_sha256")
    if not isinstance(old_config, str) or not old_config:
        mismatch("The validation file has no configuration fingerprint")
    elif old_config != current["configuration_sha256"]:
        mismatch("The effective configuration changed after validation")
    return issues


# -------------------------------------------------------------------- solve


def results_document(run_id: str, started: str, validation: Dict[str, Any], status: str,
                     result: Optional[OptimizationResult], model: Optional[HydraulicModel],
                     diagnostics: List[Dict[str, Any]]) -> Dict[str, Any]:
    solution = None
    verification = None
    attempts: List[Dict[str, Any]] = []
    algorithms: Dict[str, Dict[str, Any]] = {}
    if result is not None:
        for attempt in result.attempts:
            item = dict(attempt.__dict__)
            attempts.append(item)
            stats = algorithms.setdefault(attempt.algorithm, {
                "attempts": 0, "successes": 0, "time_s": 0.0, "simulations": 0, "best_cost": None})
            stats["attempts"] += 1
            stats["successes"] += int(attempt.success)
            stats["time_s"] += attempt.time_s
            stats["simulations"] += attempt.simulations
            if attempt.cost is not None and (stats["best_cost"] is None or attempt.cost < stats["best_cost"]):
                stats["best_cost"] = attempt.cost
        if result.x is not None and model is not None and result.verification is not None:
            solution = {
                "cost": result.cost,
                "best_algorithm": result.best_algorithm,
                "indexes": result.x,
                "pipes": model.solution_rows(result.x),
            }
            verification = {
                "feasible": result.verification.feasible,
                "max_deficit": result.verification.max_deficit,
                "nodes": model.node_rows(result.verification),
            }
    return {
        "contract": RESULTS_CONTRACT,
        "contract_version": CONTRACT_VERSION,
        "engine_version": __version__,
        "run_id": run_id,
        "status": status,
        "exit_code": EXIT_CODES[status],
        "started_at": started,
        "finished_at": utc_now(),
        "elapsed_s": None,  # total run time, set when the document is written
        "optimization_s": result.elapsed_s if result else None,
        "simulations": result.simulations if result else 0,
        "project": validation["project"],
        "inputs": validation["inputs"],
        "configuration_sha256": validation["configuration_sha256"],
        "configuration": validation["configuration"],
        "message": result.message if result else "",
        "solution": solution,
        "verification": verification,
        "attempts": attempts,
        "algorithms": algorithms,
        "diagnostics": diagnostics,
        "exports": [],
    }


def write_scn(path: Path, algorithm: str, rows: Sequence[Dict[str, Any]]) -> None:
    """Write an EPANET scenario file with [DIAMETERS] and [ROUGHNESS]."""
    from hidronexo_runtime import atomic_write_text

    lines = ["[DIAMETERS]", f"; Result for algorithm: {algorithm}", f";{'Pipe':<16}\tDiameter"]
    lines += [f" {row['pipe']:<16}\t{row['diameter']:.4f}" for row in rows]
    lines += ["", "", "[ROUGHNESS]", f";{'Pipe':<16}\tRoughness"]
    lines += [f" {row['pipe']:<16}\t{row['roughness']:.6f}" for row in rows]
    atomic_write_text(path, "\n".join(lines) + "\n")


def command_validate(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="ppno-") as workdir:
        document, _ = validate_project(Path(args.project), settings_from_args(args), Path(workdir))
    for issue in document["issues"]:
        logger.log(logging.ERROR if issue["severity"] == "error" else logging.WARNING,
                   "%s", Issue(**issue))
    if args.output:
        try:
            write_json(Path(args.output), document)
        except OSError as exc:
            logger.error("Could not write %s: %s", args.output, exc)
            return EXIT_ERROR
    logger.info("Validation %s: %s", document["status"], args.project)
    return EXIT_OK if document["status"] == "valid" else EXIT_INVALID


def command_solve(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="ppno-") as workdir:
        return _solve(args, Path(workdir))


def _solve(args: argparse.Namespace, workdir: Path) -> int:
    run_id = uuid.uuid4().hex
    started = utc_now()
    events = EventWriter(sys.stdout if args.progress == "jsonl" else None, run_id)
    cancel = CancelFlag()
    if args.stdin_control:
        cancel.listen(sys.stdin)
    settings = settings_from_args(args)
    output = Path(args.output) if args.output else None
    events("started", project=str(Path(args.project).resolve()), output=output,
           engine_version=__version__)
    if output is not None:
        # Never leave a results file of an earlier run where this run writes.
        try:
            output.unlink(missing_ok=True)
        except OSError as exc:
            logger.error("Could not remove the previous results %s: %s", output, exc)
            events("finished", status="error", exit_code=EXIT_ERROR, output=None,
                   message=f"Previous results could not be removed: {exc}")
            return EXIT_ERROR

    def finish(document: Dict[str, Any]) -> int:
        code = int(document["exit_code"])
        # Same clock as the events: validation, optimization and exports.
        document["elapsed_s"] = round(perf_counter() - events.start, 3)
        if output is not None:
            try:
                write_json(output, document)
            except (OSError, ValueError) as exc:
                logger.error("Could not write results to %s: %s", output, exc)
                events("finished", status="error", exit_code=EXIT_ERROR, output=None,
                       message=f"Results could not be written: {exc}")
                return EXIT_ERROR
        events("finished", status=document["status"], exit_code=code, output=output,
               cost=(document["solution"] or {}).get("cost"))
        return code

    validation, project = validate_project(Path(args.project), settings, workdir)
    diagnostics = list(validation["issues"])
    if args.validation:
        try:
            previous = json.loads(Path(args.validation).read_text(encoding="utf-8"))
            mismatches = compare_validation(previous, validation)
        except (OSError, ValueError) as exc:
            mismatches = [Issue("error", "validation_unreadable", f"Cannot read validation file: {exc}",
                                str(args.validation))]
        diagnostics += [issue.to_dict() for issue in mismatches]
        if mismatches:
            for issue in mismatches:
                logger.error("%s", issue)
            return finish(results_document(run_id, started, validation, "invalid", None, None, diagnostics))
    if validation["status"] != "valid" or project is None:
        for issue in validation["issues"]:
            if issue["severity"] == "error":
                logger.error("%s", Issue(**issue))
        return finish(results_document(run_id, started, validation, "invalid", None, None, diagnostics))

    result: Optional[OptimizationResult] = None
    model: Optional[HydraulicModel] = None
    try:
        model = HydraulicModel(project)
        optimizer = Optimizer(model, project.algorithms, settings, events, cancel)
        try:
            result = optimizer.run()
        except KeyboardInterrupt:
            cancel.event.set()
            result = OptimizationResult(status="cancelled", message="Interrupted")
        document = results_document(run_id, started, validation, result.status, result, model, diagnostics)
        if args.export_scn and result is not None:
            folder = Path(args.export_scn)
            exports = []
            for name, x in result.algorithm_solutions.items():
                path = folder / f"{project.inp_path.stem}_result_{name}.scn"
                try:
                    write_scn(path, name, model.solution_rows(x))
                except OSError as exc:  # an export failure must not discard the result
                    logger.warning("Could not write %s: %s", path, exc)
                    document["diagnostics"].append(Issue(
                        "warning", "export_failed", f"Could not write {path}: {exc}", str(path)).to_dict())
                    continue
                exports.append({"type": "scn", "algorithm": name, "path": str(path)})
            document["exports"] = exports
    except Exception as exc:
        logger.exception("Optimization failed")
        diagnostics.append(Issue("error", "engine_error", f"{exc.__class__.__name__}: {exc}").to_dict())
        document = results_document(run_id, started, validation, "error", result, model, diagnostics)
    finally:
        if model is not None:
            model.close()
    if args.summary and document.get("solution"):
        print_solution(document, sys.stderr)
    return finish(document)


def print_solution(document: Dict[str, Any], stream: TextIO) -> None:
    solution = document["solution"]
    stream.write(f"\n{'Pipe':>16} {'Group':>12} {'Diameter':>10} {'Rough':>10} {'Length':>10} "
                 f"{'Price':>10} {'Cost':>14}\n")
    for row in solution["pipes"]:
        stream.write(f"{row['pipe']:>16} {row['group']:>12} {row['diameter']:10.2f} {row['roughness']:10.4f} "
                     f"{row['length']:10.1f} {row['unit_price']:10.2f} {row['cost']:14.2f}\n")
    stream.write(f"TOTAL NETWORK COST: {solution['cost']:.2f} (source: {solution['best_algorithm']})\n")


# ---------------------------------------------------------------- arguments


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


def _positive(kind: Callable[[str], Any]) -> Callable[[str], Any]:
    def convert(text: str) -> Any:
        value = kind(text)
        if not value > 0 or (isinstance(value, float) and not math.isfinite(value)):
            raise argparse.ArgumentTypeError(f"must be a positive number: {text}")
        return value

    convert.__name__ = kind.__name__
    return convert


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="ppno",
        description="Pressurized Pipe Network Optimizer (PPNO) engine.",
        epilog="Exit codes: 0 success, 1 error, 2 usage, 3 invalid input, "
               "4 no feasible design, 5 cancelled.",
    )
    parser.add_argument("--version", action="version", version=f"ppno {__version__}")
    parser.add_argument("--log-level", default="info", choices=["debug", "info", "warning", "error"])
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    def common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("project", help="PPNO project file (.pno)")
        sub.add_argument("--output", help="JSON document to write")
        sub.add_argument("--seed", type=int, default=None, help="random seed for reproducible runs")
        sub.add_argument("--max-time", type=_positive(float), default=None,
                         help="time limit in seconds per metaheuristic attempt (default 120)")
        sub.add_argument("--retries", type=_positive(int), default=None,
                         help="attempts per metaheuristic (default 3)")

    validate = commands.add_parser("validate", help="check a project without optimizing")
    common(validate)
    validate.set_defaults(handler=command_validate)

    solve = commands.add_parser("solve", help="validate and optimize a project")
    common(solve)
    solve.add_argument("--validation", help="validation JSON that must match the current inputs")
    solve.add_argument("--progress", choices=["none", "jsonl"], default="none",
                       help="emit JSON Lines progress events on stdout")
    solve.add_argument("--stdin-control", action="store_true",
                       help="cancel when stdin receives 'cancel' or is closed")
    solve.add_argument("--export-scn", metavar="DIR",
                       help="write <inp>_result_<ALG>.scn for each metaheuristic")
    solve.add_argument("--summary", action="store_true", help="print the solution table on stderr")
    solve.set_defaults(handler=command_solve)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    # Compatibility: "ppno project.pno" behaves like "ppno solve project.pno --summary".
    if args_list and args_list[0].lower().endswith(".pno"):
        args_list = ["solve", *args_list, "--summary"]
    args = build_parser().parse_args(args_list)
    configure_logging(args.log_level)
    handler: Callable[[argparse.Namespace], int] = args.handler
    try:
        return handler(args)
    except KeyboardInterrupt:
        logger.error("Interrupted")
        return EXIT_CANCELLED
    except Exception:
        logger.exception("Unexpected error")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
