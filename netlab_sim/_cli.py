"""The `netlab-sim` command, which answers the time questions of a model file.

It has no gate or controller callbacks and refuses questions that need them.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from collections.abc import Callable, Sequence
from importlib.metadata import version
from pathlib import Path
from secrets import token_hex

_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)


def _write_all(write: Callable[[memoryview], int | None], document: bytes) -> None:
    remaining = memoryview(document)
    while remaining:
        written = write(remaining)
        if not written:
            raise OSError('answers write made no progress')
        remaining = remaining[written:]


def _result_mode(destination: Path) -> int:
    try:
        mode = destination.lstat().st_mode
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISREG(mode):
            return stat.S_IMODE(mode)

    # An empty file observes the default without changing the process umask.
    probe = destination.with_name(f'.{token_hex(16)}.mode')
    fd = os.open(probe, _CREATE_FLAGS, 0o666)
    try:
        try:
            return stat.S_IMODE(os.fstat(fd).st_mode)
        finally:
            os.close(fd)
    finally:
        probe.unlink(missing_ok=True)


def _replace(destination: Path, document: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    staged = destination.with_name(f'.{token_hex(16)}.tmp')
    fd = os.open(staged, _CREATE_FLAGS, 0o600)
    try:
        try:
            _write_all(lambda data: os.write(fd, data), document)
        finally:
            os.close(fd)
        staged.chmod(_result_mode(destination))
        staged.replace(destination)
    finally:
        staged.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='netlab-sim')
    commands = parser.add_subparsers(dest='command')
    command = commands.add_parser(
        'run', help='answer the time questions of a NetLab-Model file'
    )
    command.add_argument('model', type=Path, help='model file')
    command.add_argument(
        '--library',
        type=Path,
        action='append',
        default=[],
        help='library file for the model (repeatable)',
    )
    command.add_argument(
        '--question',
        action='append',
        default=[],
        help='question to answer (repeatable, default: all questions)',
    )
    results = command.add_mutually_exclusive_group()
    results.add_argument(
        '--results',
        '-r',
        metavar='FILE',
        help='answers file (default: <model_stem>.answers.json); use - for stdout',
    )
    results.add_argument(
        '--no-results',
        action='store_true',
        help='run the questions without writing answers',
    )
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    try:
        import netlab_model as nm  # pyright: ignore[reportMissingImports]
    except ModuleNotFoundError as error:
        if error.name != 'netlab_model':
            raise
        print('netlab-sim: install netlab-sim[model] to run a model', file=sys.stderr)
        return 1

    from netlab_sim._adapter import require_gate
    from netlab_sim.frontend import run

    try:
        model = nm.read_model(args.model, libraries=args.library)
        names = nm.question_order(model, args.question)
        kinds = model.questions.column('type')
        time_names = tuple(
            name
            for name in names
            if kinds.value_at(model.questions.addresses.index(name)) == 'loss_over_time'
        )
        if time_names != names:
            other = next(name for name in names if name not in time_names)
            hint = (
                f', or select only time questions with --question (available: {", ".join(time_names)})'
                if time_names
                else ''
            )
            print(
                f'netlab-sim: question {other!r} is not answered by NetLab-Sim; '
                f'use `netlab run`{hint}',
                file=sys.stderr,
            )
            return 1
        requests = tuple(nm.ask(model, name) for name in names)
        for request in requests:
            require_gate(request, None)
        answers = []
        for request in requests:
            answer = nm.attach(model, request, run(request))
            for study in answer.studies:
                for row in study.runs:
                    status = row.run['status']
                    if status == 'incomplete_baseline':
                        print(
                            f'netlab-sim: {request.question!r}: {status}',
                            file=sys.stderr,
                        )
                        return 1
            answers.append(answer)
        if not args.no_results:
            versions = {'netlab-sim': version('netlab-sim')} if answers else {}
            document = nm.project_answers(model, answers, versions=versions)
            encoded = (json.dumps(document, indent=2) + '\n').encode('utf-8')
            if args.results == '-':
                binary = sys.stdout.buffer
                # Write through the raw stream so shutdown cannot retry a failed flush.
                _write_all(getattr(binary, 'raw', binary).write, encoded)
            else:
                _replace(
                    Path(args.results or f'{args.model.stem}.answers.json'), encoded
                )
    except (OSError, TypeError, ValueError) as error:
        print(f'netlab-sim: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
