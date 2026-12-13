"""Run the README quickstart with the model extra installed."""

import re
import runpy
from pathlib import Path

import pytest


def test_readme_recovery_example(tmp_path, monkeypatch, capsys):
    pytest.importorskip('netlab_model')
    readme = (Path(__file__).resolve().parents[2] / 'README.md').read_text(
        encoding='utf-8'
    )
    (model,) = re.findall(r'^```yaml\n(.*?)^```$', readme, re.M | re.S)
    ((script, expected_stdout),) = re.findall(
        r'^```python\n(.*?)^```\n\n```text\n(.*?)^```$', readme, re.M | re.S
    )
    (tmp_path / 'recovery.yaml').write_text(model, encoding='utf-8')
    example = tmp_path / 'recovery.py'
    example.write_text(script, encoding='utf-8')
    monkeypatch.chdir(tmp_path)

    study = runpy.run_path(str(example), run_name='__main__')['study']
    control, cut = study.runs
    assert (control.context['case'], cut.context['case']) == (0, 1)
    assert control.covered == cut.covered == (0, 100)
    assert cut.lost_volume_unit == ('Gb/s', 'ms')
    assert [
        (row['interval'], row['offered'], row['delivered']) for row in control.delivery
    ] == [((0, 100), 80, 80)]
    assert [
        (row['interval'], row['offered'], row['delivered']) for row in cut.delivery
    ] == [((0, 50), 80, 40), ((50, 100), 80, 80)]
    assert (study.value('lost', 0), study.value('lost', 1)) == (0, 2000)
    assert study.value('convergence', 1) == 50
    assert capsys.readouterr().out == expected_stdout
