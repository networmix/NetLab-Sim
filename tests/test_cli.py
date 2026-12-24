"""The command and the core packages with and without optional dependencies."""

import subprocess
import sys


def python(*args):
    return subprocess.run(
        [sys.executable, *args], capture_output=True, text=True, timeout=15
    )


def test_the_core_and_the_network_runtime_need_no_other_package():
    result = python(
        '-S',
        '-c',
        'import sys, netlab_sim._base.core, netlab_sim._runtime; '
        'print(sorted({"ngraph", "netlab_model", "numpy"} & set(sys.modules)))',
    )
    assert (result.returncode, result.stdout) == (0, '[]\n'), result.stderr


def test_cli_module_import_does_not_run_the_command():
    result = python('-c', "import netlab_sim.__main__; print('import returned')")
    assert (result.returncode, result.stdout, result.stderr) == (
        0,
        'import returned\n',
        '',
    )


def test_cli_missing_optional_dependency():
    result = python('-S', '-m', 'netlab_sim', 'run', 'unused.yaml')
    assert result.returncode == 1
    assert result.stdout == ''
    assert 'install netlab-sim[model] to run a model' in result.stderr
