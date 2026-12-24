"""Design rules for the runtime, mirroring tests/test_invariants.py."""

import inspect

from netlab_sim._base import rounds
from netlab_sim._base.core import DEFERRED, NORMAL, Environment, Event
from netlab_sim._runtime import events


def _event_subclasses():
    found = []
    for module in (rounds, events):
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, Event) and cls.__module__ == module.__name__:
                found.append(cls)
    return found


def test_runtime_event_types_declare_slots_and_set_every_slot():
    env = Environment()
    instances = [
        rounds.StageEvent(env, DEFERRED, 0, lambda e: None, 0, 0.0, 0),
        events._Delivery(env, lambda e: None, None),
    ]
    covered = {type(i) for i in instances}
    for cls in _event_subclasses():
        assert '__slots__' in cls.__dict__, cls.__name__
        assert cls in covered, f'add {cls.__name__} to the instances list'
    for evt in instances:
        assert not hasattr(evt, '__dict__')
        for slot in Event.__slots__:
            assert hasattr(evt, slot), f'{type(evt).__name__} missing {slot}'


def test_band_constants():
    assert NORMAL < DEFERRED < rounds.ROUND_END < events.SETTLED
    # One settle priority, defined where deliveries are scheduled.
    assert not hasattr(rounds, 'SETTLED')
