#!/usr/bin/env bash
# Test the installed simulator with NetLab-Model and NetGraph in the worktree venv.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
project="$PWD"
python="$project/venv/bin/python"
scratch="$(mktemp -d "${TMPDIR:-/tmp}/netlab-sim-model.XXXXXXXX")"
trap 'rm -rf "${scratch:?}"' EXIT
mkdir "$scratch/src"
cp pyproject.toml README.md LICENSE "$scratch/src/"
cp -R netlab_sim "$scratch/src/"
"$python" -m pip --disable-pip-version-check wheel --no-build-isolation --no-deps --no-index --wheel-dir "$scratch" "$scratch/src"
"$python" -m pip --disable-pip-version-check install --no-deps --no-index --target "$scratch/installed" "$scratch"/netlab_sim-*.whl
test_files=(
    tests/adapters/test_model_frontend.py
    tests/adapters/test_model_cli.py
    tests/adapters/test_mt_exact_time_contract.py
    tests/adapters/test_mt_f1_capture_contract.py
)
mkdir -p "$scratch/tests/adapters"
cp tests/__init__.py "$scratch/tests/"
cp tests/adapters/__init__.py "${test_files[@]}" "$scratch/tests/adapters/"
export NETLAB_SIM_REQUIRE_MODEL=1
"$python" -m pytest --collect-only --no-cov -q "${test_files[@]}" | awk '/::/{print}' > "$scratch/checkout.ids"
cd "$scratch"
export PYTHONPATH="$scratch/installed"
"$python" -m pytest --collect-only --no-cov -q "${test_files[@]}" | awk '/::/{print}' > installed.ids
test -s checkout.ids
diff -u checkout.ids installed.ids
cat > lane.py <<'PY'
import sys
from pathlib import Path

import netlab_model
import netlab_sim
import pytest
from ngraph import frontend as ngraph_frontend


class FailOnSkip:
    def pytest_runtest_logreport(self, report):
        if report.skipped:
            pytest.exit(f"Installed adapter test skipped: {report.nodeid}", returncode=1)

    def pytest_collectreport(self, report):
        if report.skipped:
            pytest.exit(f"Installed adapter collection skipped: {report.nodeid}", returncode=1)


if __name__ == "__main__":
    from netlab_sim import _adapter, frontend

    installed = Path(sys.argv[1]).resolve()
    for module in (netlab_sim, frontend, _adapter):
        assert Path(module.__file__).resolve().is_relative_to(installed), module.__file__
    print("netlab_sim.__file__ =", netlab_sim.__file__, flush=True)
    assert Path(netlab_model.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    print("netlab_model.__file__ =", netlab_model.__file__, flush=True)
    print("ngraph.frontend.__file__ =", ngraph_frontend.__file__, flush=True)
    sys.exit(pytest.main(["--no-cov", "-q", *sys.argv[2:]], plugins=[FailOnSkip()]))
PY

"$python" lane.py "$scratch/installed" "${test_files[@]}"
