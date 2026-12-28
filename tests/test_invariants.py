"""Structural invariants that guard against drift in the core.

These tests encode design rules rather than behaviors:

* Every Event type uses ``__slots__`` (high-volume, fixed shape) and every
  constructor, inlined or not, initializes every slot declared on ``Event``.
* Environment and resources carry a ``__dict__`` so users can attach
  attributes to them.
* FIFO resource queues remove their head in O(1).
"""

import inspect
from collections import deque

import pytest

from netlab_sim._base import core, resources
from netlab_sim._base.core import (
    AllOf,
    AnyOf,
    Condition,
    Environment,
    Event,
    Process,
    Timeout,
)
from netlab_sim._base.resources import (
    Container,
    FilterStore,
    PreemptiveResource,
    PriorityResource,
    PriorityStore,
    Resource,
    Store,
)


def _event_subclasses():
    found = []
    for module in (core, resources):
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, Event) and cls.__module__ == module.__name__:
                found.append(cls)
    return found


def _build_event_instances():
    """One instance of each event type in the engine and resource modules."""
    env = Environment()
    store = Store(env)
    fstore = FilterStore(env)
    res = Resource(env)
    pres = PriorityResource(env)
    cont = Container(env, capacity=10, init=5)

    def gen(env):
        yield Timeout(env, 1)

    proc = Process(env, gen(env))
    victim = Process(env, gen(env))

    def attacker(env):
        yield Timeout(env, 0)
        victim.interrupt('x')

    Process(env, attacker(env))
    # Step until the interruption event is created but not processed.
    while not any(isinstance(e[3], core._Interruption) for e in env._queue):
        env.step()
    interruption = next(
        e[3] for e in env._queue if isinstance(e[3], core._Interruption)
    )

    class _Stub(resources.BaseResource):
        def _do_put(self, event):
            return None

        def _do_get(self, event):
            return None

    stub = _Stub(env, 1)
    fresh = Process(env, gen(env))  # its target is still the _Initialize event

    return [
        Event(env),
        Timeout(env, 1),
        proc,
        fresh._target,
        interruption,
        resources.Put(stub),
        resources.Get(stub),
        AllOf(env, [Event(env)]),
        AnyOf(env, [Event(env)]),
        Condition(env, Condition.all_events, []),
        store.put(1),
        store.get(),
        fstore.get(lambda x: True),
        res.request(),
        res.release(res.request()),
        pres.request(priority=1),
        cont.put(1),
        cont.get(1),
    ]


class TestEventSlots:
    def test_every_event_type_declares_slots(self):
        missing = [
            c.__name__ for c in _event_subclasses() if '__slots__' not in c.__dict__
        ]
        assert missing == [], f'Event types without __slots__: {missing}'

    def test_no_event_instance_has_a_dict(self):
        for evt in _build_event_instances():
            assert not hasattr(evt, '__dict__'), type(evt).__name__

    def test_every_event_constructor_sets_every_event_slot(self):
        """Constructors inline ``Event.__init__`` for speed; make sure none of
        them forgets a slot (an unset slot raises AttributeError on read)."""
        for evt in _build_event_instances():
            for slot in Event.__slots__:
                assert hasattr(evt, slot), f'{type(evt).__name__} missing {slot}'

    def test_all_public_event_types_are_covered(self):
        covered = {type(e) for e in _build_event_instances()}
        uncovered = [c.__name__ for c in _event_subclasses() if c not in covered]
        assert uncovered == [], f'add these to _build_event_instances: {uncovered}'


class TestUserExtensibleObjects:
    @pytest.mark.parametrize(
        'factory',
        [
            lambda env: env,
            lambda env: Store(env),
            lambda env: FilterStore(env),
            lambda env: PriorityStore(env),
            lambda env: Resource(env),
            lambda env: PriorityResource(env),
            lambda env: PreemptiveResource(env),
            lambda env: Container(env),
        ],
    )
    def test_accepts_arbitrary_attributes(self, factory):
        obj = factory(Environment())
        obj.tag = 'x'
        assert obj.tag == 'x'


class TestResourceQueues:
    @pytest.mark.parametrize(
        'factory',
        [
            lambda env: Store(env),
            lambda env: FilterStore(env),
            lambda env: PriorityStore(env),
            lambda env: Resource(env),
            lambda env: Container(env),
        ],
    )
    def test_fifo_queues_are_deques(self, factory):
        r = factory(Environment())
        assert isinstance(r.put_queue, deque)
        assert isinstance(r.get_queue, deque)

    def test_priority_put_queue_is_sorted(self):
        r = PriorityResource(Environment())
        assert isinstance(r.put_queue, resources.SortedQueue)
        assert isinstance(r.get_queue, deque)

    def test_resource_queue_alias(self):
        r = Resource(Environment())
        assert r.queue is r.put_queue

    def test_large_backlog_drains_in_fifo_order(self):
        env = Environment()
        res = Resource(env, capacity=1)
        order = []

        def user(env, i):
            with res.request() as req:
                yield req
                order.append(i)
                yield Timeout(env, 1)

        n = 2000
        for i in range(n):
            Process(env, user(env, i))
        env.run()
        assert order == list(range(n))
        assert len(res.queue) == 0
        assert res.count == 0


class TestTriggerLoopProtocol:
    """The trigger loop must honor the ``_do_put``/``_do_get`` return
    protocol for custom resources, including non-head (bypass) removal."""

    class _MatchStore(resources.BaseResource):
        """Puts are served out of order: a get claims the pending put holding
        its exact item, and that put is then completed by the put loop even
        when it is not at the head of the queue."""

        class _Put(resources.Put):
            __slots__ = ('item', 'claimed')

            def __init__(self, store, item):
                self.item = item
                self.claimed = False
                super().__init__(store)

        class _Get(resources.Get):
            __slots__ = ('item',)

            def __init__(self, store, item):
                self.item = item
                super().__init__(store)

        def __init__(self, env):
            super().__init__(env, capacity=float('inf'))

        def put(self, item):
            return self._Put(self, item)

        def get(self, item):
            return self._Get(self, item)

        def _do_put(self, event):
            if event.claimed:
                event.succeed()
            return True  # keep scanning: later puts may be claimed too

        def _do_get(self, event):
            for put_event in self.put_queue:
                if put_event.item == event.item and not put_event.claimed:
                    put_event.claimed = True
                    event.succeed(put_event.item)
                    break
            return True

    def test_non_head_put_is_removed_from_the_middle_of_the_queue(self):
        env = Environment()
        store = self._MatchStore(env)
        got = []
        done = []

        def producer(env):
            yield store.put('a') & store.put('b') & store.put('c')
            done.append(env.now)

        def consumer(env):
            yield Timeout(env, 1)
            got.append((yield store.get('b')))  # served from index 1
            got.append((yield store.get('c')))  # served from index 1 again
            got.append((yield store.get('a')))  # served from the head

        Process(env, producer(env))
        Process(env, consumer(env))
        env.run()
        assert got == ['b', 'c', 'a']
        assert done == [1]
        assert len(store.put_queue) == 0
        assert len(store.get_queue) == 0

    def test_queue_mutation_inside_do_put_is_detected(self):
        """A ``_do_put`` that reorders the queue under the loop's feet must be
        caught by the invariant guard rather than corrupt the queue."""
        env = Environment()

        class Broken(resources.BaseResource):
            def _do_put(self, event):
                if len(self.put_queue) < 2:
                    return None  # first put stays pending
                # Loop is at index 0; move that event to the tail, then
                # trigger it, so the head is no longer the triggered event.
                self.put_queue.remove(event)
                self.put_queue.append(event)
                event.succeed()
                return None

            def _do_get(self, event):
                return None

        broken = Broken(env, capacity=1)
        first = resources.Put(broken)
        assert not first.triggered
        with pytest.raises(RuntimeError, match='Put queue invariant violated'):
            resources.Put(broken)


def test_public_surface_includes_the_shared_bgp_rules():
    """Check the public modules without importing Model.

    This check needs no optional package; the frontend's own names are
    checked in the model lane, which installs NetLab-Model.
    """
    import pkgutil

    import netlab_sim

    assert {n for n in vars(netlab_sim) if not n.startswith('_')} <= {'bgp', 'frontend'}
    public = {
        info.name
        for info in pkgutil.iter_modules(netlab_sim.__path__)
        if not info.name.startswith('_')
    }
    assert public == {'bgp', 'frontend'}


@pytest.mark.parametrize(
    'owner, name',
    [
        ('netlab_sim._base.core:Environment', 'timeout'),
        ('netlab_sim._base.core:Environment', 'process'),
        ('netlab_sim._base.core:Environment', 'event'),
        ('netlab_sim._base.core:Environment', 'all_of'),
        ('netlab_sim._base.core:Environment', 'any_of'),
        ('netlab_sim._model.network:Network', '__getitem__'),
        ('netlab_sim._model.entities:Device', '__getitem__'),
        ('netlab_sim._model.entities:Interface', 'admin_down'),
        ('netlab_sim._model.entities:Interface', 'admin_up'),
        ('netlab_sim._model.routing:RibState', 'candidates'),
        ('netlab_sim._runtime.simulation:Simulation', 'retry'),
        ('netlab_sim._runtime.simulation:Simulation', 'reset_agent'),
        ('netlab_sim._model.contracts', 'replace'),
        ('netlab_sim._model.contracts', 'unchanged'),
        ('netlab_sim._model.addressing', 'IPV4'),
        ('netlab_sim._model.addressing', 'IPV6'),
        ('netlab_sim._runtime.pipeline', 'SETTLED'),
        ('netlab_sim._base.resources', 'StorePut'),
        ('netlab_sim._base.resources', 'Request'),
    ],
)
def test_one_route_per_operation(owner, name):
    """Each operation has one spelling: no shortcut that only forwards."""
    import importlib

    module, _, attribute = owner.partition(':')
    target = importlib.import_module(module)
    if attribute:
        target = getattr(target, attribute)
    assert not hasattr(target, name)


def test_configuration_and_packet_sizes_carry_no_unit_names():
    import dataclasses

    from netlab_sim._model import packets
    from netlab_sim._model.contracts import AgentConfig

    names = {f.name for f in dataclasses.fields(AgentConfig)}
    assert 'size_limit' in names and not any('byte' in n for n in names)
    assert hasattr(packets, 'srh_size') and not hasattr(packets, 'srh_bytes')


def test_sim_reads_netlab_model_only_through_its_public_names():
    """No source imports a private NetLab-Model module or reads a private
    attribute that Sim does not define itself, whatever object it reads it from.

    A private name that Sim also defines for its own objects is not caught.
    """
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / 'netlab_sim'
    trees = {path: ast.parse(path.read_text()) for path in sorted(root.rglob('*.py'))}
    defined = set()
    for tree in trees.values():
        scopes = [tree, *(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef))]
        for scope in scopes:
            for statement in scope.body:
                if isinstance(statement, ast.Assign | ast.AnnAssign):
                    targets = (
                        statement.targets
                        if isinstance(statement, ast.Assign)
                        else [statement.target]
                    )
                    defined |= {
                        name.id
                        for target in targets
                        for name in ast.walk(target)
                        if isinstance(name, ast.Name)
                    }
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                defined.add(node.name)
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                defined.add(node.attr)
    found = []
    for path, tree in trees.items():
        for node in ast.walk(tree):
            where = f'{path.name}:{getattr(node, "lineno", 0)}'
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                if node.module.startswith('netlab_model.') or (
                    node.module == 'netlab_model'
                    and any(a.name.startswith('_') for a in node.names)
                ):
                    found.append(where)
            elif isinstance(node, ast.Import):
                found += [
                    where for a in node.names if a.name.startswith('netlab_model.')
                ]
            elif (
                isinstance(node, ast.Attribute)
                and not isinstance(node.ctx, ast.Store)
                and node.attr.startswith('_')
                and not node.attr.startswith('__')
                and node.attr not in defined
            ):
                found.append(f'{where} .{node.attr}')
    assert found == []


def test_imports_keep_the_clock_and_work_rules_independent_of_the_network():
    """Check imports inside functions and under TYPE_CHECKING as well."""
    import ast
    import sys
    from importlib.util import resolve_name
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / 'netlab_sim'
    allowed = {
        '_base.__init__': set(),
        '_base.exceptions': set(),
        '_base.core': {'_base.exceptions'},
        '_base.prng': set(),
        '_base.resources': {'_base.core'},
        '_base.rounds': {'_base.core', '_base.exceptions'},
        '_changes': {'_base.core'},
        '_admission': set(),
        '_campaigns': {'_base.core'},
        '_health': {'_base.core'},
        '_operations': {'_admission', '_campaigns', '_health', 'netlab_model'},
        'bgp': set(),
        '_model': {'_model', '_base.core', '_base.exceptions', 'bgp'},
        '_runtime': {
            '_runtime',
            '_model',
            '_base.core',
            '_base.exceptions',
            '_base.prng',
            '_base.rounds',
        },
        '_agents': {'_agents', '_model', '_base.core', 'bgp'},
    }

    def unit(parts):
        # Each module of the base has its own rule, so a user names it.
        return '.'.join(parts[: 2 if parts[0] == '_base' else 1])

    violations = []
    for path in sorted(root.rglob('*.py')):
        relative = path.relative_to(root)
        layer = unit(relative.with_suffix('').parts)
        if layer not in allowed:
            assert not layer.startswith('_base.'), f'{relative} needs its own rule'
            continue
        package = '.'.join(('netlab_sim', *relative.parent.parts))
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [entry.name for entry in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = resolve_name('.' * node.level + (node.module or ''), package)
                names = [f'{base}.{entry.name}' for entry in node.names]
            else:
                continue
            for name in names:
                module, _, member = name.partition('.')
                if module == 'netlab_sim':
                    dependency = unit(member.split('.'))
                elif module in sys.stdlib_module_names:
                    continue
                else:
                    dependency = module
                if dependency not in allowed[layer]:
                    violations.append(f'{relative}:{node.lineno} imports {name}')
    assert not violations
