"""Publish attached time answers through the standalone command."""

import json
import os
import signal
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from importlib.metadata import version
from pathlib import Path

import pytest

from tests.adapters.test_model_frontend import (
    maintenance_document,
    model_document,
    n,
    run,
    source_case,
    with_fault,
)


def write_model(path, doc):
    path.write_text(n.write_model(n.build_model(doc)), encoding='utf-8')
    return path


def invoke(path, *args, **kwargs):
    return subprocess.run(
        [sys.executable, '-m', 'netlab_sim', 'run', str(path), *args],
        cwd=path.parent,
        capture_output=True,
        timeout=15,
        check=False,
        **kwargs,
    )


def test_time_answers_need_no_netgraph(tmp_path):
    src = write_model(tmp_path / 'time.yaml', with_fault(model_document(), 'B-D'))
    script = (
        'import sys; sys.modules.update(ngraph=None, netgraph_core=None); '
        'from netlab_sim._cli import main; sys.exit(main())'
    )
    args = ('run', str(src), '--question', 'time', '-r', '-')
    done = subprocess.run(
        [sys.executable, '-c', script, *args],
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert (done.returncode, done.stderr) == (0, b'')
    assert [a['question'] for a in json.loads(done.stdout)['answers']] == ['time']


def test_cli_refuses_workflow_and_preserves_existing_output(tmp_path):
    src = write_model(tmp_path / 'time.yaml', model_document())
    output = tmp_path / 'answers.json'
    good = invoke(src, '--question', 'time', '-r', str(output))
    assert (good.returncode, good.stdout, good.stderr) == (0, b'', b'')
    original = output.read_bytes()
    assert n.read_answers(output)['answers'][0]['question'] == 'time'

    with src.open('a', encoding='utf-8') as model:
        model.write('\nworkflow: [{type: SimStudy, name: study}]\n')
    refused = invoke(src, '--question', 'time', '-r', str(output))
    assert (refused.returncode, refused.stdout) == (1, b'')
    assert b"undeclared section 'workflow'" in refused.stderr
    assert output.read_bytes() == original


@pytest.mark.parametrize('unit,end,install', [('ms', 100, 50), ('s', 0.1, 0.05)])
def test_diamond_answer_from_stdout(tmp_path, unit, end, install):
    doc = with_fault(model_document(time=unit, horizon=end, fib=install), 'B-D')
    doc['units']['precision'] = 0.001
    src = write_model(tmp_path / 'diamond.yaml', doc)
    child = invoke(src, '--question', 'time', '-r', '-')
    assert (child.returncode, child.stderr) == (0, b'')
    assert list(tmp_path.iterdir()) == [src]
    out = tmp_path / 'stdout.json'
    out.write_bytes(child.stdout)
    document = n.read_answers(out)

    model = n.read_model(src)
    request = n.ask(model, 'time')
    attached = n.attach(model, request, run(request))
    assert document == n.project_answers(
        model, (attached,), versions={'netlab-sim': version('netlab-sim')}
    )
    assert document['schema'] == 'netlab-answers/10'
    assert document['provenance'] == {
        'view_digest': n.view_digest(model),
        'versions': {
            'netlab-model': version('netlab-model'),
            'netlab-sim': version('netlab-sim'),
        },
    }
    (answer,) = document['answers']
    assert (answer['question'], answer['type'], answer['solver'], answer['q']) == (
        'time',
        'loss_over_time',
        'netlab-sim',
        1,
    )
    (study,) = answer['result']['studies']
    assert study['records'] == {}
    control, cut = study['runs']
    stable = Fraction(str(install))
    horizon = Fraction(str(end))

    def wire(value):
        return value.numerator if value.denominator == 1 else str(value)

    period = [0, wire(horizon)]
    assert control['context']['control'] is True
    assert 'control' not in cut['context']
    assert control['case'] == source_case(chance=0)
    assert cut['case'] == source_case(
        links=('B-D',),
        causes=({'failure': 'cut', 'effect': 'down', 'element': {'link': 'B-D'}},),
        chance=1,
    )
    (attached_study,) = attached.studies
    for i, reading in enumerate((control, cut)):
        assert reading['context']['case'] == i
        assert reading['context']['question'] == 'time'
        assert reading['context']['study'] == 'cut'
        assert reading['run'] == {
            'status': 'converged',
            'horizon': wire(horizon),
            'covered': period,
            'quiet_time': 0,
            'precision': '1/1000',
            'time_unit': unit,
            'rate_unit': 'Gb/s',
        }
        loss = 5 * stable if i else Fraction(0)
        downtime = stable if i else Fraction(0)
        assert reading['loss'] == [
            {
                'period': period,
                'leaf': {'demand': 'd', 'expansion': 0},
                'volume': wire(loss),
            }
        ]
        assert reading['downtime'] == [
            {'period': period, 'demand': 'd', 'duration': wire(downtime)}
        ]
        assert attached_study.value('lost', i) == loss
        assert attached_study.value('downtime', i) == (downtime,)
        assert attached_study.value('peak', i) == Fraction(10 if i else 5, 11)
        assert attached_study.value('stable_from', i) == downtime
        assert 'tables_at' not in reading and 'delivery' not in reading
    all_paths = [
        {'link': 'A-B', 'from': 'A'},
        {'link': 'A-C', 'from': 'A'},
        {'link': 'B-D', 'from': 'B'},
        {'link': 'C-D', 'from': 'C'},
    ]
    assert control['peak'] == {
        'utilization': '5/11',
        'start': 0,
        'directions': all_paths,
    }
    assert cut['peak'] == {
        'utilization': '10/11',
        'start': wire(stable),
        'directions': all_paths[1::2],
    }
    assert control['convergence'] == {'stable_from': 0}
    assert cut['convergence'] == {
        'stable_from': wire(stable),
        'last_fib_update': wire(stable),
    }
    assert control['events'] == []
    assert cut['events'] == [
        {
            'instant': 0,
            'position': 1,
            'element': {'link': 'B-D'},
            'kind': 'failed',
            'cause': {'kind': 'case', 'failure': 'cut'},
            'change': {'down': {'nodes': [], 'links': [{'link': 'B-D'}], 'edges': []}},
        }
    ]


def test_results_modes_and_order(tmp_path, monkeypatch, capsys, mocker):
    from netlab_sim._cli import main

    doc = model_document(time='ms', horizon=100, fib=50)
    doc['questions'] = {
        'z': doc['questions']['time'],
        'a': {**doc['questions']['time'], 'horizon': 120},
    }
    source = write_model(tmp_path / 'study.yaml', doc)
    monkeypatch.chdir(tmp_path)
    default = tmp_path / 'study.answers.json'
    explicit = tmp_path / 'other' / 'answers.json'
    stdout = tmp_path / 'stdout.json'
    called = mocker.spy(n, 'project_answers')
    attaches = mocker.spy(n, 'attach')
    args = ['run', str(source), '--question', 'z', '--question', 'a']

    assert main(args + ['--no-results']) == 0
    assert capsys.readouterr() == ('', '')
    assert attaches.call_count == 2
    called.assert_not_called()
    assert list(tmp_path.iterdir()) == [source]

    assert main(args) == 0
    assert main(args + ['--results', str(explicit)]) == 0
    assert main(args + ['-r', '-']) == 0
    capture = capsys.readouterr()
    assert capture.err == ''
    stdout.write_text(capture.out, encoding='utf-8')
    assert called.call_count == 3
    assert all(
        [a.question for a in call.args[1]] == ['a', 'z']
        for call in called.call_args_list
    )
    answer = n.read_answers(default)
    assert n.read_answers(explicit) == n.read_answers(stdout) == answer
    assert [
        (a['question'], a['result']['studies'][0]['runs'][0]['run']['horizon'])
        for a in answer['answers']
    ] == [('a', 120), ('z', 100)]

    assert main(args + ['--no-results']) == 0
    assert called.call_count == 3 and capsys.readouterr() == ('', '')
    assert n.read_answers(default) == answer


def test_empty_selection_writes_only_module_version(tmp_path):
    doc = model_document()
    doc['questions'] = {}
    src = write_model(tmp_path / 'empty.yaml', doc)
    child = invoke(src)
    assert (child.returncode, child.stdout, child.stderr) == (0, b'', b'')
    document = n.read_answers(tmp_path / 'empty.answers.json')
    assert document['answers'] == []
    assert document['provenance']['versions'] == {
        'netlab-model': version('netlab-model')
    }


@pytest.mark.parametrize(
    'flags,message',
    [
        (['-r', '-', '--no-results'], b'not allowed with argument'),
        (
            ['--results-file', 'old.json'],
            b'unrecognized arguments: --results-file old.json',
        ),
    ],
)
def test_invalid_result_arguments(tmp_path, flags, message):
    src = write_model(tmp_path / 'study.yaml', model_document())
    child = invoke(src, '--question', 'time', *flags)
    assert (child.returncode, child.stdout) == (2, b'')
    assert message in child.stderr
    assert list(tmp_path.iterdir()) == [src]


@pytest.mark.parametrize(
    'mode,failure,rc,message',
    [
        (mode, failure, rc, message)
        for failure, rc, message, modes in [
            ('later-run', 1, 'netlab-sim: later refusal\n', ('stdout', 'file')),
            (
                'baseline',
                1,
                "netlab-sim: 'z': incomplete_baseline\n",
                ('stdout', 'file', 'no-results'),
            ),
            ('interrupt', 130, '', ('stdout', 'file')),
            (
                'projection',
                1,
                'netlab-sim: test projection refused\n',
                ('stdout', 'file'),
            ),
            (
                'encoding',
                1,
                'netlab-sim: Object of type object is not JSON serializable\n',
                ('stdout', 'file'),
            ),
        ]
        for mode in modes
    ],
)
def test_failures_publish_nothing(
    tmp_path, monkeypatch, capsys, mocker, mode, failure, rc, message
):
    from netlab_sim import frontend
    from netlab_sim._cli import main

    doc = model_document(time='ms', horizon=100, fib=50)
    doc['questions'] = {'a': doc['questions']['time'], 'z': doc['questions']['time']}
    src = write_model(tmp_path / 'study.yaml', doc)
    output = tmp_path / 'study.answers.json'
    output.write_bytes(b'old answer')
    monkeypatch.chdir(tmp_path)
    ordered = []
    actual = run

    def simulate(request):
        ordered.append(request.question)
        if request.question == 'z':
            if failure == 'later-run':
                raise n.Refused((n.Refusal('test', 'later refusal'),))
            if failure == 'baseline':
                return actual(request, baseline_iterations=1)
            if failure == 'interrupt':
                raise KeyboardInterrupt
        return actual(request)

    monkeypatch.setattr(frontend, 'run', simulate)
    if failure == 'projection':
        project = mocker.patch.object(
            n, 'project_answers', side_effect=ValueError('test projection refused')
        )
    elif failure == 'encoding':
        project = mocker.patch.object(n, 'project_answers', return_value=object())
    else:
        project = mocker.spy(n, 'project_answers')

    flag = {
        'stdout': ['-r', '-'],
        'file': ['-r', str(output)],
        'no-results': ['--no-results'],
    }[mode]
    args = ['run', str(src), *flag]
    assert main(args) == rc
    assert ordered == ['a', 'z']
    assert project.call_count == int(failure in {'projection', 'encoding'})
    assert capsys.readouterr() == ('', message)
    assert output.read_bytes() == b'old answer'
    assert set(tmp_path.iterdir()) == {src, output}


@pytest.mark.parametrize('fail', [False, True])
def test_file_commit_is_one_atomic_replacement(tmp_path, monkeypatch, capsys, fail):
    from netlab_sim._cli import main

    src = write_model(tmp_path / 'study.yaml', model_document())
    output = tmp_path / 'answers.json'
    sentinel = b'old answer'
    output.write_bytes(sentinel)
    replace = Path.replace
    calls = []

    def spy(staged, destination):
        assert destination == output
        assert staged.parent == output.parent and staged != output
        assert output.read_bytes() == sentinel
        document = n.read_answers(staged)
        assert [a['question'] for a in document['answers']] == ['time']
        calls.append(staged)
        if fail:
            raise OSError('test replacement refused')
        return replace(staged, destination)

    monkeypatch.setattr(Path, 'replace', spy)
    assert main(['run', str(src), '--question', 'time', '-r', str(output)]) == int(fail)
    (temporary,) = calls
    assert not temporary.exists()
    assert capsys.readouterr() == (
        '',
        'netlab-sim: test replacement refused\n' if fail else '',
    )
    if fail:
        assert output.read_bytes() == sentinel
    else:
        assert n.read_answers(output)['answers'][0]['question'] == 'time'


def test_standalone_scheduled_cut_and_hard_drain(tmp_path):
    outage = with_fault(model_document(time='ms', horizon=100, fib=50), 'B-D')
    del outage['questions']['time']['failures']
    outage['questions']['time']['outages'] = [
        {'failures': 'cut', 'start': 20, 'end': 90}
    ]
    src = write_model(tmp_path / 'outage.yaml', outage)
    maintenance = maintenance_document()
    plan = maintenance['maintenance']['upgrade']
    del plan['gate']
    plan['select']['nodes'] = ['B']
    work = write_model(tmp_path / 'maintenance.yaml', maintenance)

    def reading(path):
        child = invoke(path, '--question', 'time')
        assert (child.returncode, child.stdout, child.stderr) == (0, b'', b'')
        (a,) = n.read_answers(path.with_suffix('.answers.json'))['answers']
        (s,) = a['result']['studies']
        (r,) = s['runs']
        return r

    scheduled = reading(src)
    assert [r['volume'] for r in scheduled['loss']] == [250]
    assert [r['duration'] for r in scheduled['downtime']] == [50]
    assert [e['cause'] for e in scheduled['events']] == [
        {
            'cause': {'failure': 'cut', 'effect': 'down', 'element': {'link': 'B-D'}},
            'interval': [20, 90],
        },
    ] * 2
    assert [
        (e['instant'], e['kind'], e['element'], e['change'])
        for e in scheduled['events']
    ] == [
        (
            20,
            'outage_start',
            {'link': 'B-D'},
            {'down': {'nodes': [], 'links': [{'link': 'B-D'}], 'edges': []}},
        ),
        (
            90,
            'outage_end',
            {'link': 'B-D'},
            {'down': {'nodes': [], 'links': [], 'edges': []}},
        ),
    ]
    drained = reading(work)
    empty = {'nodes': [], 'links': [], 'edges': []}
    assert [r['volume'] for r in drained['loss']] == [0]
    assert [
        (e['instant'], e['kind'], e['element'], e['change']) for e in drained['events']
    ] == [
        (
            0,
            'task_start',
            {'task': ['upgrade', 'nodes', 'B']},
            {'drained': {'hard': {**empty, 'nodes': ['B']}, 'soft': empty}},
        ),
        (
            60,
            'task_end',
            {'task': ['upgrade', 'nodes', 'B']},
            {'drained': {'hard': empty, 'soft': empty}},
        ),
    ]


@pytest.mark.parametrize('encoding', ['utf-16', 'utf-8-sig'])
def test_stdout_and_file_use_the_same_utf8(tmp_path, encoding):
    source = write_model(tmp_path / 'model.yaml', model_document())
    target, captured = tmp_path / 'file.json', tmp_path / 'stdout.json'
    env = dict(os.environ, PYTHONIOENCODING=encoding)
    stdout = invoke(source, '--question', 'time', '-r', '-', env=env)
    file = invoke(source, '--question', 'time', '-r', str(target), env=env)
    assert (stdout.returncode, stdout.stderr) == (0, b'')
    assert (file.returncode, file.stdout, file.stderr) == (0, b'', b'')
    captured.write_bytes(stdout.stdout)
    assert n.read_answers(captured) == n.read_answers(target)
    assert stdout.stdout == target.read_bytes()


@pytest.mark.skipif(os.name != 'posix', reason='requires POSIX nonblocking pipes')
@pytest.mark.parametrize('full', [False, True])
def test_nonblocking_pipe_cannot_report_success_for_incomplete_output(tmp_path, full):
    doc = model_document()
    doc['questions'] = {f'q{i}': doc['questions']['time'] for i in range(80)}
    source = write_model(tmp_path / 'model.yaml', doc)
    control = invoke(source, '-r', '-')
    assert (control.returncode, control.stderr) == (0, b'')
    target = tmp_path / 'control.json'
    target.write_bytes(control.stdout)
    assert len(n.read_answers(target)['answers']) == 80

    read_fd, write_fd = os.pipe()
    filler = bytearray()
    with os.fdopen(read_fd, 'rb') as reader:
        try:
            os.set_blocking(write_fd, False)
            if full:
                # Large writes fill the pipe, then single bytes take any slack.
                for block in (b'x' * 4096, b'x'):
                    while True:
                        try:
                            count = os.write(write_fd, block)
                        except BlockingIOError:
                            break
                        filler.extend(block[:count])
            child = subprocess.run(
                [
                    sys.executable,
                    '-u',
                    '-m',
                    'netlab_sim',
                    'run',
                    str(source),
                    '-r',
                    '-',
                ],
                cwd=tmp_path,
                stdout=write_fd,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
        finally:
            os.close(write_fd)
        received = reader.read()
    assert (child.returncode, child.stderr.startswith(b'netlab-sim: ')) == (1, True)
    assert received.startswith(filler)
    prefix = received[len(filler) :]
    assert control.stdout.startswith(prefix) and len(prefix) < len(control.stdout)
    assert bool(prefix) is not full


def test_closed_pipe_exits_with_documented_status(tmp_path):
    source = write_model(tmp_path / 'model.yaml', model_document())
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        child = subprocess.run(
            [
                sys.executable,
                '-m',
                'netlab_sim',
                'run',
                str(source),
                '--question',
                'time',
                '-r',
                '-',
            ],
            cwd=tmp_path,
            stdout=write_fd,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
    finally:
        os.close(write_fd)
    assert child.returncode == 1
    assert child.stderr.startswith(b'netlab-sim: ')
    assert b'Exception ignored' not in child.stderr


def test_file_publication_from_worker_thread(tmp_path):
    from netlab_sim._cli import main

    source = write_model(tmp_path / 'model.yaml', model_document())
    target = tmp_path / 'answers.json'
    with ThreadPoolExecutor(max_workers=1) as pool:
        status = pool.submit(
            main, ['run', str(source), '--question', 'time', '-r', str(target)]
        )
        assert status.result(timeout=15) == 0
    assert n.read_answers(target)['answers'][0]['question'] == 'time'


@pytest.mark.parametrize('existing', [False, True])
def test_interrupt_during_staged_write_cleans_up(tmp_path, monkeypatch, existing):
    from netlab_sim._cli import main

    source = write_model(tmp_path / 'model.yaml', model_document())
    target = tmp_path / 'answers.json'
    if existing:
        target.write_bytes(b'old answer')
    args = ['run', str(source), '--question', 'time', '-r', str(target)]
    write = os.write

    def interrupt(fd, data):
        assert write(fd, data[:12]) == 12
        signal.raise_signal(signal.SIGINT)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'write', interrupt)
        assert main(args) == 130
    assert set(tmp_path.iterdir()) == ({source, target} if existing else {source})
    if existing:
        assert target.read_bytes() == b'old answer'
    assert main(args) == 0
    assert n.read_answers(target)['answers'][0]['question'] == 'time'


@pytest.mark.skipif(os.name != 'posix', reason='requires POSIX file modes')
@pytest.mark.parametrize('existing,mode', [(False, 0o664), (True, 0o640)])
def test_replacement_uses_private_stage_then_existing_or_default_mode(
    tmp_path, existing, mode
):
    source = write_model(tmp_path / 'model.yaml', model_document())
    target = tmp_path / 'answers.json'
    if existing:
        target.write_bytes(b'old answer')
        target.chmod(mode)
    probe = """
import os
import stat
import sys
from pathlib import Path
from netlab_sim._cli import main

mode = int(sys.argv[1])
write, replace = os.write, Path.replace
seen = []

def inspect_write(fd, data):
    actual = stat.S_IMODE(os.fstat(fd).st_mode)
    assert actual == 0o600, oct(actual)
    seen.append('private')
    return write(fd, data)

def inspect_replace(staged, destination):
    assert seen and seen[-1] == 'private'
    assert stat.S_IMODE(staged.stat().st_mode) == mode
    seen.append('final')
    return replace(staged, destination)

os.write, Path.replace = inspect_write, inspect_replace
rc = main(sys.argv[2:])
assert seen and seen[-1] == 'final'
raise SystemExit(rc)
"""
    child = subprocess.run(
        [
            sys.executable,
            '-c',
            probe,
            str(mode),
            'run',
            str(source),
            '--question',
            'time',
            '-r',
            str(target),
        ],
        cwd=tmp_path,
        capture_output=True,
        timeout=15,
        check=False,
        umask=0o002,
    )
    assert (child.returncode, child.stdout, child.stderr) == (0, b'', b'')
    assert stat.S_IMODE(target.stat().st_mode) == mode
    assert set(tmp_path.iterdir()) == {source, target}
    assert n.read_answers(target)['answers'][0]['question'] == 'time'


@pytest.mark.parametrize('ends', [(60, 70), (70, 60)])
def test_scheduled_cause_preserves_each_authored_interval(tmp_path, ends):
    outage = with_fault(model_document(time='ms', horizon=100, fib=50), 'B-D')
    del outage['questions']['time']['failures']
    intervals = list(zip((10, 20), ends, strict=True))
    outage['questions']['time']['outages'] = [
        {'failures': 'cut', 'start': start, 'end': end} for start, end in intervals
    ]
    src = write_model(tmp_path / 'outage.yaml', outage)
    child = invoke(src, '--question', 'time', '-r', '-')
    assert (child.returncode, child.stderr) == (0, b'')
    output = tmp_path / 'answers.json'
    output.write_bytes(child.stdout)
    (answer,) = n.read_answers(output)['answers']
    (study,) = answer['result']['studies']
    (row,) = study['runs']
    # Outages that start after zero are only events: the source case is healthy.
    assert row['case'] == source_case(chance=1)
    assert [(e['instant'], e['kind'], e['cause']) for e in row['events']] == sorted(
        (
            instant,
            kind,
            {
                'cause': {
                    'failure': 'cut',
                    'effect': 'down',
                    'element': {'link': 'B-D'},
                },
                'interval': [start, end],
            },
        )
        for start, end in intervals
        for instant, kind in ((start, 'outage_start'), (end, 'outage_end'))
    )


@pytest.mark.parametrize('stall', [None, 0, False], ids=['none', 'zero', 'progress'])
def test_bytes_are_written_until_complete_or_stalled(stall):
    from netlab_sim._cli import _write_all

    data = b'netlab-answers'
    written = bytearray()

    def write(remaining):
        if written and stall is not False:
            return stall
        size = min(3, len(remaining))
        written.extend(remaining[:size])
        return size

    if stall is False:
        _write_all(write, data)
        assert written == data
    else:
        with pytest.raises(OSError, match='answers write made no progress'):
            _write_all(write, data)
        assert written == data[:3]
