import math

import numpy as np
import pytest

from ppno import hydraulic
from ppno.hydraulic import HydraulicError, HydraulicModel
from ppno.project import load_project
from ppno.solvers import ALGORITHMS


def open_model(path):
    project, issues = load_project(path, ALGORITHMS)
    assert project is not None, issues
    return HydraulicModel(project)


def test_model_arrays_and_cost(small_project):
    with open_model(small_project) as model:
        assert model.valid
        assert model.dimension == 3
        assert list(model.ubound) == [5, 5, 5]
        expected = float(np.dot(model.lengths, [45.73, 70.40, 278.28]))
        assert model.cost([0, 1, 5]) == pytest.approx(expected)
        with pytest.raises(ValueError):
            model.cost([0, 1, 6])
        with pytest.raises(ValueError):
            model.cost([0, 1])
        with pytest.raises(ValueError):
            model.cost([0, np.nan, 1])
        assert list(model.clip([-3, 2.6, 99])) == [0, 3, 5]


def test_unknown_ids_are_reported(small_project):
    text = small_project.read_text(encoding="utf-8")
    small_project.write_text(text.replace("3 A", "999 A").replace("3 30", "888 30"), encoding="utf-8")
    with open_model(small_project) as model:
        assert not model.valid
        assert {(i.code, i.entity) for i in model.issues} == {
            ("pipe_not_found", "999"), ("node_not_found", "888")}


def test_evaluation_is_independent_of_previous_state(examples):
    """New York case: the old engine accepted this design or not depending on history."""
    x = [9, 4, 3, 0, 0, 0, 2, 0, 0, 0, 0, 0, 4, 8, 9, 1, 6, 4, 4, 0, 3]
    with open_model(examples / "example_2.pno") as model:
        results = []
        for previous in ([0] * 21, [8, 6, 3, 0, 0, 0, 3, 0, 0, 0, 0, 0, 6, 8, 9, 1, 8, 5, 7, 0, 6], x):
            model.evaluate(previous)
            results.append(model.evaluate(x).max_deficit)
        assert max(results) == min(results)
        assert results[0] > 0  # genuinely infeasible


def test_failed_simulation_is_never_feasible(small_project, monkeypatch):
    with open_model(small_project) as model:
        assert model.evaluate([5, 5, 5]).feasible

        def broken(*_args):
            raise RuntimeError("toolkit failure")

        monkeypatch.setattr(model.et, "ENrunH", broken)
        evaluation = model.evaluate([5, 5, 5], deficits=True)
        assert not evaluation.ok and not evaluation.feasible
        assert evaluation.max_deficit == math.inf
        assert "toolkit failure" in evaluation.error


def test_non_converged_step_is_a_failure(small_project, monkeypatch):
    with open_model(small_project) as model:
        monkeypatch.setattr(model.et, "ENgetstatistic", lambda code: 1.0)
        assert not model.evaluate([5, 5, 5]).ok


def test_partial_update_fails_the_whole_evaluation(small_project, monkeypatch):
    with open_model(small_project) as model:
        real = model.et.ENsetlinkvalue
        calls = {"n": 0}

        def flaky(index, code, value):
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("cannot set")
            return real(index, code, value)

        monkeypatch.setattr(model.et, "ENsetlinkvalue", flaky)
        with pytest.raises(HydraulicError, match="Could not update pipe"):
            model.apply([1, 1, 1])
        assert not model.evaluate([1, 1, 1]).feasible
        monkeypatch.setattr(model.et, "ENsetlinkvalue", real)
        assert model.evaluate([5, 5, 5]).feasible  # recovered, model fully rewritten


def test_resources_released_after_partial_open(small_project, monkeypatch):
    project, _ = load_project(small_project, ALGORITHMS)
    et = hydraulic._toolkit()
    real_open_h = et.ENopenH

    def failing():
        raise RuntimeError("openH failed")

    monkeypatch.setattr(et, "ENopenH", failing)
    with pytest.raises(HydraulicError):
        HydraulicModel(project)
    monkeypatch.setattr(et, "ENopenH", real_open_h)
    with HydraulicModel(project) as model:  # the global EPANET project was closed
        assert model.evaluate([5, 5, 5]).feasible


def test_one_model_per_process(small_project):
    project, _ = load_project(small_project, ALGORITHMS)
    with HydraulicModel(project):
        with pytest.raises(HydraulicError, match="already open"):
            HydraulicModel(project)
    HydraulicModel(project).close()


def test_reports(small_project):
    with open_model(small_project) as model:
        evaluation = model.evaluate([5, 5, 5], deficits=True)
        rows = model.solution_rows([5, 5, 5])
        assert rows[0]["diameter"] == 1016.0 and rows[0]["cost"] == pytest.approx(rows[0]["length"] * 278.28)
        nodes = model.node_rows(evaluation)
        assert [n["node"] for n in nodes] == ["2", "3"]
        assert all(n["min_computed_pressure"] >= 30 for n in nodes)


def test_incremental_update_matches_full_update(examples):
    rng = np.random.default_rng(3)
    project, _ = load_project(examples / "example_3.pno", ALGORITHMS)
    with HydraulicModel(project) as model:
        vectors = [rng.integers(model.lbound, model.ubound + 1) for _ in range(4)]
        incremental = [model.evaluate(x, deficits=True).max_deficit for x in vectors]
    fresh = []
    for x in vectors:
        with HydraulicModel(project) as model:
            fresh.append(model.evaluate(x, deficits=True).max_deficit)
    assert incremental == fresh


def test_cost_bounds_use_extreme_prices_not_extreme_diameters(small_project):
    with open_model(small_project) as model:
        # Non-monotonic catalog: the largest diameter is not the dearest one
        # and the smallest is not the cheapest one.
        model.prices[:, :6] = [50.0, 10.0, 80.0, 20.0, 90.0, 30.0]
        low, high = model.cost_bounds()
        length = float(model.lengths.sum())
        assert low == pytest.approx(10.0 * length)
        assert high == pytest.approx(90.0 * length)
        assert low < model.cost(model.lbound) and high > model.cost(model.ubound)
