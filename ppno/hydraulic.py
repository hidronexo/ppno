"""Hydraulic model of a PPNO problem: decision variables, costs and EPANET evaluation.

All EPANET calls of the engine live here. The module uses the legacy (global
state) entoolkit API, so only one :class:`HydraulicModel` can be open per
process; the CLI runs one optimization per process.

An evaluation is valid only when every pipe update succeeds and every
hydraulic time step converges. Any toolkit error, non-converged step or
non-finite result makes the evaluation unusable and therefore infeasible.
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from numpy.typing import ArrayLike

from .project import Issue, Project

logger = logging.getLogger(__name__)

# EPANET initH flag: re-initialize flows (10) so that every evaluation is
# independent of the previous one, without saving a hydraulics file.
_INIT_REINITIALIZE_FLOWS = 10

_open_model: Optional["HydraulicModel"] = None


def _toolkit() -> Any:
    """Return the legacy entoolkit API, imported on first use."""
    from entoolkit import legacy  # local import keeps project parsing EPANET-free

    return legacy


class HydraulicError(RuntimeError):
    """The hydraulic model could not be opened or updated."""


@dataclass(frozen=True)
class Evaluation:
    """Outcome of one hydraulic simulation of a candidate solution.

    ``ok`` is False when the simulation failed; such an evaluation is never
    feasible and ``max_deficit`` is ``math.inf``.
    """

    ok: bool
    feasible: bool
    cost: float
    max_deficit: float
    deficits: Optional[np.ndarray] = None
    gradients: Optional[np.ndarray] = None
    error: Optional[str] = None


class HydraulicModel:
    """Problem representation bound to an open EPANET model.

    Use as a context manager, or call :meth:`close`, to release EPANET even
    after a partial opening.
    """

    def __init__(self, project: Project):
        global _open_model
        if _open_model is not None:
            raise HydraulicError("Another hydraulic model is already open in this process")
        self.project = project
        self.et = _toolkit()
        self._file_open = False
        self._hydraulics_open = False
        self.simulations = 0
        _open_model = self
        try:
            self._open()
            self._build()
        except Exception:
            self.close()
            raise

    # ----------------------------------------------------------------- lifecycle

    def _open(self) -> None:
        et = self.et
        try:
            et.ENopen(str(self.project.epanet_inp_path), os.devnull)
            self._file_open = True
            et.ENopenH()
            self._hydraulics_open = True
        except Exception as exc:
            raise HydraulicError(f"EPANET could not open {self.project.inp_path.name}: {exc}") from exc
        try:
            et.ENsetstatusreport(0)
        except Exception:
            logger.debug("EPANET status report could not be disabled", exc_info=True)
        self.accuracy = float(et.ENgetoption(et.EN_ACCURACY))

    def close(self) -> None:
        """Release EPANET resources; safe to call several times."""
        global _open_model
        et = self.et
        if self._hydraulics_open:
            self._hydraulics_open = False
            try:
                et.ENcloseH()
            except Exception:
                logger.debug("ENcloseH failed", exc_info=True)
        if self._file_open:
            self._file_open = False
            try:
                et.ENclose()
            except Exception:
                logger.debug("ENclose failed", exc_info=True)
        if _open_model is self:
            _open_model = None

    def __enter__(self) -> "HydraulicModel":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------- construction

    def _build(self) -> None:
        """Resolve EPANET indexes and build the decision-variable arrays."""
        et = self.et
        project = self.project
        issues: List[Issue] = []
        name = str(project.path)

        link_indexes: List[int] = []
        lengths: List[float] = []
        for pipe in project.pipes:
            try:
                index = int(et.ENgetlinkindex(pipe.pipe_id))
            except Exception:
                issues.append(Issue("error", "pipe_not_found",
                                    f"Pipe '{pipe.pipe_id}' not found in the EPANET model",
                                    name, "PIPES", pipe.line, pipe.pipe_id))
                continue
            link_type = int(et.ENgetlinktype(index))
            if link_type not in (et.EN_CVPIPE, et.EN_PIPE):
                issues.append(Issue("error", "link_not_pipe",
                                    f"Link '{pipe.pipe_id}' is not a pipe",
                                    name, "PIPES", pipe.line, pipe.pipe_id))
                continue
            length = float(et.ENgetlinkvalue(index, et.EN_LENGTH))
            if not math.isfinite(length) or length <= 0:
                issues.append(Issue("error", "pipe_length",
                                    f"Pipe '{pipe.pipe_id}' has a non-positive length",
                                    name, "PIPES", pipe.line, pipe.pipe_id))
                continue
            link_indexes.append(index)
            lengths.append(length)

        node_indexes: List[int] = []
        for node in project.pressures:
            try:
                node_indexes.append(int(et.ENgetnodeindex(node.node_id)))
            except Exception:
                issues.append(Issue("error", "node_not_found",
                                    f"Node '{node.node_id}' not found in the EPANET model",
                                    name, "PRESSURES", node.line, node.node_id))
        self.issues = issues
        if any(issue.is_error for issue in issues):
            return

        self.dimension = len(project.pipes)
        self.link_indexes = np.array(link_indexes, dtype=np.int32)
        self.lengths = np.array(lengths, dtype=np.float64)
        self.node_indexes = np.array(node_indexes, dtype=np.int32)
        self.min_pressures = np.array([n.min_pressure for n in project.pressures], dtype=np.float64)
        self.lbound = np.zeros(self.dimension, dtype=np.int32)
        self.ubound = np.array([len(project.catalog[p.group]) - 1 for p in project.pipes], dtype=np.int32)
        width = int(np.max(self.ubound)) + 1
        # Padded per-pipe tables; padding is never addressed because of ubound.
        self.diameters = np.zeros((self.dimension, width))
        self.roughness = np.zeros((self.dimension, width))
        self.prices = np.zeros((self.dimension, width))
        for row, pipe in enumerate(project.pipes):
            for column, entry in enumerate(project.catalog[pipe.group]):
                self.diameters[row, column] = entry.diameter
                self.roughness[row, column] = entry.roughness
                self.prices[row, column] = entry.price
        self._rows = np.arange(self.dimension)
        self._applied: Optional[np.ndarray] = None

    @property
    def valid(self) -> bool:
        return not any(issue.is_error for issue in self.issues)

    # -------------------------------------------------------------- evaluation

    def as_indexes(self, x: ArrayLike) -> np.ndarray:
        """Return ``x`` as an int32 index vector, rejecting invalid values."""
        array = np.asarray(x, dtype=np.float64)
        if array.shape != (self.dimension,) or not np.all(np.isfinite(array)):
            raise ValueError("Solution vector has the wrong size or non-finite values")
        indexes = np.rint(array).astype(np.int32)
        if np.any(indexes < self.lbound) or np.any(indexes > self.ubound):
            raise ValueError("Solution vector has indexes outside the catalog bounds")
        return indexes

    def clip(self, x: ArrayLike) -> np.ndarray:
        """Round and clip any vector to valid catalog indexes."""
        array = np.nan_to_num(np.asarray(x, dtype=np.float64), nan=0.0)
        return np.clip(np.rint(array), self.lbound, self.ubound).astype(np.int32)

    def cost(self, x: ArrayLike) -> float:
        """Investment cost: sum of pipe length times unit price."""
        indexes = self.as_indexes(x)
        return float(np.dot(self.lengths, self.prices[self._rows, indexes]))

    def cost_bounds(self) -> Tuple[float, float]:
        """Cheapest and dearest possible investment: each pipe at its lowest
        and highest catalog price. Economic bounds only; neither design is
        necessarily feasible, and with non-monotonic prices neither is the
        smallest or largest diameter design."""
        low = high = 0.0
        for row, top in enumerate(self.ubound):
            prices = [float(price) for price in self.prices[row, : int(top) + 1]]
            low += float(self.lengths[row]) * min(prices)
            high += float(self.lengths[row]) * max(prices)
        return low, high

    def apply(self, x: ArrayLike) -> np.ndarray:
        """Write diameters and roughness of ``x`` into EPANET.

        Raises :class:`HydraulicError` if any pipe cannot be updated, so no
        evaluation is ever made on a partially updated model.
        """
        indexes = self.as_indexes(x)
        previous = self._applied
        # Only pipes that differ from the vector known to be in EPANET are
        # written; after any failure the whole vector is written again.
        self._applied = None
        changed = range(self.dimension) if previous is None else np.flatnonzero(indexes != previous)
        et = self.et
        for position in changed:
            link = int(self.link_indexes[position])
            index = int(indexes[position])
            try:
                et.ENsetlinkvalue(link, et.EN_DIAMETER, float(self.diameters[position, index]))
                et.ENsetlinkvalue(link, et.EN_ROUGHNESS, float(self.roughness[position, index]))
            except Exception as exc:
                pipe_id = self.project.pipes[position].pipe_id
                raise HydraulicError(f"Could not update pipe '{pipe_id}': {exc}") from exc
        self._applied = indexes.copy()
        return indexes

    def evaluate(self, x: ArrayLike, deficits: bool = False, gradients: bool = False) -> Evaluation:
        """Simulate ``x`` over all time steps and check minimum pressures.

        ``deficits`` returns the worst deficit per constrained node and
        ``gradients`` the worst unit headloss per decision pipe (for UH).
        """
        indexes = self.as_indexes(x)
        cost = float(np.dot(self.lengths, self.prices[self._rows, indexes]))
        et = self.et
        worst = np.full(len(self.node_indexes), -math.inf)
        unit_headloss = np.zeros(self.dimension) if gradients else None
        self.simulations += 1
        try:
            self.apply(indexes)
            et.ENinitH(_INIT_REINITIALIZE_FLOWS)
            while True:
                et.ENrunH()
                relative_error = float(et.ENgetstatistic(et.EN_RELATIVEERROR))
                if not math.isfinite(relative_error) or relative_error > self.accuracy:
                    raise HydraulicError(
                        f"Hydraulic step did not converge (relative error {relative_error:g})"
                    )
                for position, node in enumerate(self.node_indexes):
                    pressure = float(et.ENgetnodevalue(int(node), et.EN_PRESSURE))
                    deficit = self.min_pressures[position] - pressure
                    if not math.isfinite(deficit):
                        raise HydraulicError("Non-finite pressure returned by EPANET")
                    if deficit > worst[position]:
                        worst[position] = deficit
                if unit_headloss is not None:
                    for position, link in enumerate(self.link_indexes):
                        headloss = float(et.ENgetlinkvalue(int(link), et.EN_HEADLOSS))
                        gradient = abs(headloss) / self.lengths[position]
                        if gradient > unit_headloss[position]:
                            unit_headloss[position] = gradient
                if et.ENnextH() == 0:
                    break
        except Exception as exc:
            self._applied = None
            message = str(exc) or exc.__class__.__name__
            logger.debug("Hydraulic evaluation failed: %s", message)
            return Evaluation(False, False, cost, math.inf, None, None, message)
        max_deficit = float(worst.max())
        return Evaluation(
            ok=True,
            feasible=max_deficit <= 0.0,
            cost=cost,
            max_deficit=max_deficit,
            deficits=worst if deficits else None,
            gradients=unit_headloss,
        )

    # ----------------------------------------------------------------- reports

    def solution_rows(self, x: ArrayLike) -> List[Dict[str, Any]]:
        """Per-pipe description of a solution."""
        indexes = self.as_indexes(x)
        rows = []
        for position, pipe in enumerate(self.project.pipes):
            index = int(indexes[position])
            length = float(self.lengths[position])
            price = float(self.prices[position, index])
            rows.append({
                "pipe": pipe.pipe_id,
                "group": pipe.group,
                "index": index,
                "diameter": float(self.diameters[position, index]),
                "roughness": float(self.roughness[position, index]),
                "length": length,
                "unit_price": price,
                "cost": length * price,
            })
        return rows

    def node_rows(self, evaluation: Evaluation) -> List[Dict[str, Any]]:
        """Per-node worst deficit of an evaluation computed with ``deficits=True``."""
        if evaluation.deficits is None:
            return []
        rows = []
        for position, node in enumerate(self.project.pressures):
            deficit = float(evaluation.deficits[position])
            rows.append({
                "node": node.node_id,
                "min_pressure": node.min_pressure,
                "min_computed_pressure": node.min_pressure - deficit,
                "deficit": deficit,
            })
        return rows
