# PPNO — agent instructions

Follow the central policy in `hidronexo-meta/AGENTS.md`.

- Visibility and license: public, `Apache-2.0` (see `repos.toml` in `hidronexo-meta`). Authors, commits, and public metadata use `HIDRONEXO <opensource@hidronexo.com>`.
- Core paths (no UI imports): `ppno/project.py`, `ppno/hydraulic.py`, `ppno/optimizer.py`, `ppno/solvers.py`, `ppno/cli.py`.
- `ppno_gui/gui.py` is the only Tk-dependent module. It runs the engine as a subprocess (`python -m ppno.cli`) and must not import `ppno`, NumPy, SciPy, PyGMO or entoolkit. Contracts: the "Engine Contract" section of `README.md`.
- Runtime dependency: `entoolkit` (public). Keep `ppno` free of private runtime dependencies.
- Exception: `pygmo` is installed through conda-forge by Pixi; `pip install` skips it on Windows.
