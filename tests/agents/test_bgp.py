"""BGP sessions, choice and advertisement, checked by what the traffic loses.

Times are in milliseconds. Unless a case says otherwise, a port notices a
failure in 20, a decision and an SPF run take 10, a link passes a message in 1
and a new forwarding table takes 50. Demand is 80 units, so a case that loses
half of it for 91 ms loses 3640.
"""

from dataclasses import dataclass, replace
from fractions import Fraction

import pytest

from netlab_sim._agents import BgpAgent, BgpConfig
from netlab_sim._agents.bgp import BgpState, Update
from netlab_sim._base.core import Environment
from netlab_sim._loads import loss_cause
from netlab_sim._model import contracts as c
from netlab_sim._model.addressing import to_int
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network
from netlab_sim._model.routing import Nexthop
from netlab_sim._model.state import PMap
from netlab_sim._runtime import Simulation
from netlab_sim._runtime.agents import AgentBatchError
from netlab_sim._runtime.timeline import FibEvent
from netlab_sim.bgp import Path
from tests.agents.test_locality import guard

DRAINED = 4294967294


def of(value, name):
    """One value for all routers or a value for each."""
    return value[name] if isinstance(value, dict) else value


@dataclass(frozen=True)
class Net:
    """AS numbers by router; links with a metric inside an AS, None between two."""

    asn: dict
    links: dict
    demand: tuple[str, str]

    def but(self, asn=(), links=(), without=(), demand=None):
        kept = {k: v for k, v in self.links.items() if k not in without}
        return Net(
            {**self.asn, **dict(asn)}, {**kept, **dict(links)}, demand or self.demand
        )


FABRIC = Net(
    {'L1': 65001, 'L2': 65002, 'L3': 65003, 'S1': 64512, 'S2': 64512},
    {f'{leaf}-{spine}': None for leaf in ('L1', 'L2', 'L3') for spine in ('S1', 'S2')},
    ('L2', 'L1'),
)
BACKBONE = Net(
    dict.fromkeys(('R', 'P1', 'P2', 'E1', 'E2'), 65000) | {'X': 65100},
    {'R-P1': 10, 'R-P2': 10, 'P1-P2': 5, 'P1-E1': 5, 'P2-E1': 9, 'P2-E2': 15}
    | {'E1-X': None, 'E2-X': None},
    ('R', 'X'),
)
# Behind E2 the way to X is one AS longer.
UNEQUAL = BACKBONE.but({'Y': 65200}, {'E2-Y': None, 'Y-X': None}, without=['E2-X'])
# S and Y share an AS but no link. Once E1 is drained, R has two equal paths to X.
SITES = Net(
    {'S': 65300, 'R': 65000, 'E1': 65000, 'E2': 65000, 'X': 65100, 'Y': 65300},
    {'R-E1': 1, 'R-E2': 1001} | dict.fromkeys(('S-R', 'E1-X', 'E2-Y', 'Y-X')),
    ('S', 'X'),
)


class Lab:
    def __init__(
        self,
        net,
        *,
        delay=1,
        delays=(),
        back=(),
        detect=20,
        slow=(),
        decide=10,
        install=50,
        local_repair=True,
        multipath=True,
        drain_asn=DRAINED,
        agents=(),
    ):
        self.net = Network(q=1)
        self.net.clock = lambda: 0
        self.ip = {name: f'10.0.0.{i}' for i, name in enumerate(net.asn, 1)}
        self.address = {name: to_int(ip)[0] for name, ip in self.ip.items()}
        self.links = {}
        ports = {name: [] for name in net.asn}
        area = {name: {name} for name in net.asn}
        for name, ip in self.ip.items():
            self.net.add_device(
                name, local_repair=local_repair, fib_update_time=install, spf_delay=10
            ).add_loopback('lo', ipv4=(f'{ip}/32',))
        for link, metric in net.links.items():
            a, b = link.split('-')
            ends = [
                self.net.device(near).add_ethernet(
                    far,
                    speed=1000,
                    unnumbered=True,
                    metric=metric or 1,
                    igp=metric is not None,
                    carrier_delay_down=200 if near in slow else of(detect, near),
                )
                for near, far in ((a, b), (b, a))
            ]
            there, back_ = dict(delays).get(
                link, (delay, 15 if link in back else delay)
            )
            self.links[link] = self.net.add_link(*ends, delay=there, delay_back=back_)
            if metric is None:
                ports[a].append(b)
                ports[b].append(a)
            else:
                for name in (joined := area[a] | area[b]):
                    area[name] = joined
        if any(len(names) > 1 for names in area.values()):
            self.net.add_source(oracle_igp)
        for name, asn in net.asn.items():
            config = BgpConfig(
                asn,
                self.address[name],
                tuple(far for far in net.asn if far in ports[name]),
                tuple(
                    self.address[n] for n in net.asn if n in area[name] and n != name
                ),
                multipath,
                drain_asn,
                of(decide, name),
            )
            self.net.add_agent(name, dict(agents).get(name, BgpAgent)(config))
        source, target = net.demand
        self.net.add_demand('d', source, self.ip[target], 80)
        self.sim = Simulation(Environment(initial_time=-1000), self.net)
        self.sim.run_until(0)

    def act(self, actions):
        for action in actions.split(', '):
            self.act_once(*action.split())

    def act_once(self, verb, *names):
        for name in names:
            if verb == 'cut':
                self.links[name].fail()
            elif verb == 'mend':
                self.links[name].restore()
            elif verb in ('stop', 'start'):
                self.net.device(name).configure(enabled=verb == 'start')
            elif name in self.links:  # drain
                for near, far in (name.split('-'), name.split('-')[::-1]):
                    self.net.device(near).interface(far).configure(as_path_prepend=1)
            else:
                self.net.device(name).configure(as_path_prepend=1, drain_metric=1000)

    def run(self, events, until=1000):
        """Loss in total and as ``(start, end, cause)``."""
        for at, action in events.items():
            self.sim.at(at, lambda action=action: self.act(action))
        self.sim.run_until(until)
        steps = {}
        for event in self.sim.timeline.placement_events():
            steps[max(event.time, 0)] = {
                loss_cause(reason): int(lost) for reason, lost in event.dropped if lost
            }
        total, spans = 0, []
        for start, end in zip(steps, [*steps, until][1:], strict=True):
            total += sum(steps[start].values()) * (end - start)
            for cause in sorted(steps[start]):
                if spans and spans[-1][1:] == (start, cause):
                    start_, _, _ = spans.pop()
                    spans.append((start_, end, cause))
                else:
                    spans.append((start, end, cause))
        return total, spans

    def state(self, name) -> BgpState:
        return self.sim.state.devices[name].agents['bgp'].state

    def sent(self, name, peer, target):
        """The path to a router that another one last advertised to a peer."""
        key = peer if peer in self.state(name).sessions else self.address[peer]
        return self.state(name).sessions[key].sent.get((self.address[target], 32))


PAIR = Net({'A': 65001, 'B': 65002}, {'A-B': None}, ('A', 'B'))
# R loses its way to E and Y at 530 and hears of Z again at 535.
SPLIT = Net(
    {'R': 65000, 'E': 65000, 'X': 65100, 'Y': 65200, 'Z': 65300},
    {'R-E': 1, 'E-Y': None, 'R-X': None, 'X-Z': None},
    ('R', 'Z'),
)
DOWN_THEN_WITHDRAWN = [(0, 80, 'down'), (80, 91, 'no_route')]
CASES = {
    # A spine keeps its route until 80 and the leaf keeps the spine until 91.
    'link': (FABRIC, {}, {0: 'cut L1-S1'}, 3640, DOWN_THEN_WITHDRAWN),
    'one path': (
        FABRIC,
        {'multipath': False},
        {0: 'cut L1-S1'},
        7280,
        DOWN_THEN_WITHDRAWN,
    ),
    'exact time': (
        FABRIC,
        {'delay': Fraction(1, 3)},
        {0: 'cut L1-S1'},
        40 * (90 + Fraction(1, 3)),
        [(0, 80, 'down'), (80, 90 + Fraction(1, 3), 'no_route')],
    ),
    'router': (FABRIC, {}, {0: 'stop S1'}, 800, [(0, 20, 'down')]),
    # The port change does not start the installation, the new table does.
    'no local repair': (
        FABRIC,
        {'local_repair': False},
        {0: 'cut L2-S1'},
        3200,
        [(0, 80, 'down')],
    ),
    # Spine 1 has a way through leaf 3, but its own AS is on it.
    'own AS on the way': (
        FABRIC,
        {},
        {0: 'cut L1-S1 L2-S2'},
        80000,
        [(0, 80, 'down'), (80, 1000, 'no_route')],
    ),
    'repair and second cut': (
        FABRIC,
        {},
        {0: 'cut L1-S1', 300: 'mend L1-S1', 600: 'cut L1-S2'},
        7280,
        DOWN_THEN_WITHDRAWN + [(600, 680, 'down'), (680, 691, 'no_route')],
    ),
    # The spine withdraws at 30, though its port is up again since 25.
    'short cut': (
        FABRIC,
        {'delay': 50},
        {0: 'cut L1-S1', 25: 'mend L1-S1'},
        3400,
        [(0, 25, 'down'), (80, 140, 'no_route')],
    ),
    # Leaf 1 noticed nothing. Its peer sends a Cease and opens again.
    'one end notices': (
        FABRIC,
        {'slow': ('L1',)},
        {0: 'cut L1-S1', 25: 'mend L1-S1'},
        1000,
        [(0, 25, 'down')],
    ),
    # Leaf 1 sends into the dead link until its own port notices.
    'slow sender': (
        FABRIC.but(demand=('L1', 'L2')),
        {'slow': ('L1', 'L2', 'L3')},
        {0: 'cut L1-S1'},
        8000,
        [(0, 200, 'down')],
    ),
    # Nobody noticed that spine 1 was off, so it still has its sessions.
    'unnoticed stop': (
        FABRIC,
        {},
        {0: 'stop S1', 10: 'start S1', 11: 'stop S2'},
        1200,
        [(0, 10, 'down'), (11, 31, 'down')],
    ),
    # New sessions would leave spine 1 without routes for a while.
    'unnoticed stop, slow links': (
        FABRIC,
        {'delay': 50},
        {0: 'stop S1', 10: 'start S1'},
        400,
        [(0, 10, 'down')],
    ),
    # The withdrawal reaches leaf 2 at 31 and the leaf acts on it once it is back.
    'message during a stop': (
        FABRIC,
        {},
        {0: 'cut L1-S1', 35: 'stop L2', 45: 'start L2'},
        3800,
        [(0, 35, 'down'), (45, 80, 'down'), (80, 105, 'no_route')],
    ),
    # Leaf 2 starts to decide at 33, when it is back, not at 28.
    'message during a stop, soon back': (
        FABRIC,
        {},
        {0: 'cut L1-S1', 28: 'stop L2', 33: 'start L2'},
        3520,
        [(0, 28, 'down'), (33, 80, 'down'), (80, 93, 'no_route')],
    ),
    # B sends a Cease and opens at 14. A sees both at 15, drops the old
    # connection and sends at 18. B gets the table at 58 and decides at 61.
    'Cease after an UPDATE': (
        PAIR.but({'C': 65003}, {'A-C': None}, demand=('B', 'A')),
        {
            'delays': {'A-B': (40, 1)},
            'detect': {'A': 100, 'B': 1, 'C': 1},
            'decide': 3,
            'install': 0,
        },
        {10: 'cut A-B, drain A', 13: 'mend A-B'},
        4000,
        [(10, 13, 'down'), (14, 61, 'no_route')],
    ),
    # The second session is up at 23. A reads its UPDATE at 33, after the second
    # cut, and opens a third one. That is up at 35 and B's table comes at 38.
    'second cut before the decision': (
        PAIR,
        {
            'delay': 2,
            'detect': {'A': 1, 'B': 100},
            'decide': {'A': 10, 'B': 1},
            'install': 0,
        },
        {10: 'cut A-B', 13: 'mend A-B', 27: 'cut A-B', 30: 'mend A-B'},
        2160,
        [(10, 13, 'down'), (21, 45, 'no_route')],
    ),
    # A noticed the cut at 11 and still sends the Cease at 21. Traffic to a
    # router that is off does not count as lost.
    'cut before a stop': (
        PAIR.but(demand=('B', 'A')),
        {'delay': 10, 'detect': {'A': 1, 'B': 100}, 'install': 0},
        {10: 'cut A-B', 13: 'mend A-B', 15: 'stop A', 17: 'start A'},
        1840,
        [(10, 13, 'down'), (41, 61, 'no_route')],
    ),
    # Both ends give the session up, A at 21 and B at 31. The next is up at 41 and
    # B, which nothing has woken since, answers at 61.
    'both ends notice': (
        PAIR,
        {'delay': 20, 'detect': 1, 'decide': {'A': 10, 'B': 20}, 'install': 0},
        {10: 'cut A-B', 13: 'mend A-B'},
        5840,
        [(10, 13, 'down'), (21, 91, 'no_route')],
    ),
    # The IGP withdrawal at 530 starts the decision. News of Z at 535 joins it.
    'next hop still out of reach': (
        SPLIT,
        {'install': 0},
        {0: 'cut X-Z', 500: 'cut R-E', 502: 'mend X-Z'},
        43200,
        [(0, 30, 'down'), (30, 540, 'no_route')],
    ),
    'drained spine': (FABRIC, {}, {0: 'drain S1', 300: 'stop S1'}, 0, []),
    'drained fabric link': (FABRIC, {}, {0: 'drain L1-S1', 300: 'cut L1-S1'}, 0, []),
    # The IGP installs at 80 and the choice that follows from it joins in.
    'core link': (BACKBONE, {}, {0: 'cut P1-E1'}, 6400, [(0, 80, 'down')]),
    'exit router': (BACKBONE, {}, {0: 'stop E1'}, 6400, [(0, 80, 'down')]),
    # E1 turns to E2 at 80, through P2. P2 hears of it later and still sends to E1.
    'exit link': (
        BACKBONE,
        {},
        {0: 'cut E1-X'},
        7280,
        [(0, 80, 'down'), (80, 91, 'loop')],
    ),
    # E1 reaches P2 only once its own table is new, at 80. P2 hears it at 82 and
    # decides at 92, though it finished an installation of its own at 80.
    'exit link and the way to it': (
        BACKBONE,
        {},
        {0: 'cut P2-E1 E1-X'},
        11360,
        [(0, 80, 'down'), (80, 142, 'loop')],
    ),
    # An UPDATE takes the delays from E1, not the 15 ms on the way back.
    'slow way back': (
        BACKBONE.but({}, {'E1-P1': 5, 'E1-P2': 9}, without=['P1-E1', 'P2-E1']),
        {'back': ('E1-P1', 'E1-P2')},
        {0: 'cut E1-X'},
        7280,
        [(0, 80, 'down'), (80, 91, 'loop')],
    ),
    # One BGP path still uses every equal IGP path to its next hop.
    'one path over equal IGP paths': (
        BACKBONE.but({}, {'P2-E1': 5}),
        {'multipath': False},
        {0: 'cut P1-E1'},
        3200,
        [(0, 80, 'down')],
    ),
    'drained exit': (BACKBONE, {}, {0: 'drain E1', 300: 'stop E1'}, 0, []),
    'drained shorter exit': (UNEQUAL, {}, {0: 'drain E1', 300: 'stop E1'}, 0, []),
    'drained exit link': (
        BACKBONE,
        {},
        {0: 'drain E1-X', 300: 'cut E1-X'},
        880,
        [(71, 82, 'loop')],
    ),
    'drained only exit': (
        BACKBONE.but(without=['E2-X']),
        {},
        {0: 'drain E1'},
        0,
        [],
    ),
}
# R tells S of the path that avoids the drained E1. It leads through the AS of S.
for number in (DRAINED, 64512):
    CASES[f'equal paths, drain number {number}'] = (
        SITES,
        {'drain_asn': number},
        {0: 'drain E1'},
        80 * 908,
        [(92, 1000, 'no_route')],
    )


@pytest.mark.parametrize('name', CASES)
def test_loss(name):
    net, settings, events, total, spans = CASES[name]
    assert Lab(net, **settings).run(events) == (total, spans)


def test_network_that_fell_apart_comes_to_rest():
    net = Net({'A': 65000, 'B': 65000, 'X': 65100}, {'A-B': 1, 'B-X': None}, ('A', 'X'))
    lab = Lab(net)
    lab.run({10: 'cut B-X', 20: 'cut A-B'}, until=30)
    lab.sim.run()
    assert lab.sim.env.now == 100  # the last installation
    lab.sim.settle()
    # The internal session waited for its path.
    lab.act('mend A-B, mend B-X')
    lab.sim.run()
    assert lab.sent('B', 'A', 'X') == Path((65100,), next_hop=lab.address['B'])


@pytest.mark.parametrize(
    ('detect_a', 'detect_b', 'stops', 'write'),
    [
        (50, 15, ((20, 30),), 290),
        (5, 500, ((20, 30),), 240),
        (5, 500, ((25, 30),), 240),
        (5, 500, ((20, 30), (38, 45)), 255),
        (5, 500, ((225, 230),), 430),
        (5, 500, ((20, None),), None),
    ],
)
def test_fib_during_router_stop(detect_a, detect_b, stops, write):
    net = PAIR.but({'C': 65003}, dict.fromkeys(('A-C', 'B-C')))
    lab = Lab(net, detect={'A': detect_a, 'B': detect_b, 'C': 500}, install=200)
    events = {10: 'cut A-B'}
    for stop, start in stops:
        events[stop] = 'stop A'
        if start is not None:
            events[start] = 'start A'
    lab.run(events)
    assert [
        (e.time, tuple(hop.split()[0] for hop in e.nexthops))
        for e in lab.sim.timeline.select(kind=FibEvent, since=10)
        if e.device == 'A' and e.prefix == f'{lab.ip["B"]}/32'
    ] == ([(write, ('C',))] if write is not None else [(720, ())])


def test_remove_router_with_a_waiting_fib():
    net = PAIR.but({'C': 65003}, dict.fromkeys(('A-C', 'B-C')))
    lab = Lab(net, detect={'A': 5, 'B': 500, 'C': 500}, install=200)

    def remove():
        with lab.net.batch():
            lab.net.remove_demand('d')
            lab.net.remove_device('A')

    def replace_device():
        a = lab.net.add_device('A', fib_update_time=50)
        a.add_route('192.0.2.0/24', [Nexthop.blackhole()])

    lab.sim.at(10, lambda: lab.links['A-B'].fail())
    lab.sim.at(20, lambda: lab.net.device('A').configure(enabled=False))
    lab.sim.at(26, remove)
    lab.sim.at(30, replace_device)
    lab.sim.run_until(1000)
    assert [
        (e.time, e.prefix)
        for e in lab.sim.timeline.select(kind=FibEvent, since=27)
        if e.device == 'A'
    ] == [(80, '192.0.2.0/24')]


def test_each_session_has_one_connection_and_carries_only_changes(monkeypatch):
    lab = Lab(FABRIC)
    transport = lab.sim.state.transport
    assert transport is not None
    connections = transport.connections.values()
    assert len(connections) == len(FABRIC.links)
    assert all(conn.state == c.ESTABLISHED for conn in connections)
    for link in FABRIC.links:
        a, b = link.split('-')
        assert (
            lab.state(a).sessions[b].connection == lab.state(b).sessions[a].connection
        )
    heard, deliver = [], lab.sim.agents.deliver

    def listen(device, agent, entry, **kwargs):
        if isinstance(entry, c.Delivery):
            heard.append((entry.time, device, entry.payload))
        return deliver(device, agent, entry, **kwargs)

    monkeypatch.setattr(lab.sim.agents, 'deliver', listen)
    lab.run({0: 'cut L3-S1'})
    # Both ends tell their other peers, who have nothing to add.
    assert heard == [
        (31, near, Update(((lab.address[lost], 32),), ()))
        for near, lost in (('S2', 'S1'), ('L1', 'L3'), ('L2', 'L3'))
    ]


def test_advertised_attributes():
    lab = Lab(BACKBONE)
    own, x = lab.address['E1'], 'X'
    assert lab.sent('E1', x, 'R') == Path((65000,))
    assert lab.sent('E1', 'R', x) == Path((65100,), next_hop=own)
    assert lab.sent('E1', 'R', 'E1') == Path(next_hop=own)
    assert lab.sent('R', 'E1', x) is None  # heard inside the AS, stays there
    lab.run({0: 'drain E1'}, until=100)
    assert lab.sent('E1', x, 'R') == Path((65000,) * 2)
    assert lab.sent('E1', 'R', x) == Path((DRAINED, 65100), next_hop=own)
    assert lab.sent('E1', 'R', 'E1') == Path(next_hop=own)
    # The port adds its own repeat. X repeats too, so E1 now prefers E2's path.
    lab.run({100: 'drain E1-X'})
    assert lab.sent('E1', x, 'R') == Path((65000,) * 3)
    assert lab.sent('E1', 'R', x) is None


def test_local_preference_goes_before_path_length():
    class Preferred(BgpAgent):
        """Prefers what it hears on its ports."""

        def _decide(self, ctx, sessions):
            for port in self.config.params.ports:
                if port in sessions:
                    learned = sessions[port].learned.items()
                    paths = PMap((k, replace(p, local_pref=200)) for k, p in learned)
                    sessions = sessions.set(
                        port, replace(sessions[port], learned=paths)
                    )
            return super()._decide(ctx, sessions)

    plain, preferred = Lab(UNEQUAL), Lab(UNEQUAL, agents={'E2': Preferred})
    for lab, exit_ in ((plain, 'E1'), (preferred, 'E2')):
        (route,) = [
            row
            for row in lab.sim.state.devices['R'].ribs[4].rows_of(c.ClientId('bgp'))
            if row.prefix[0] == lab.address['X']
        ]
        assert [hop.address for hop in route.nexthops] == [lab.address[exit_]]
    assert preferred.sent('E2', 'R', 'X').local_pref == 200
    assert preferred.sent('E2', 'Y', 'R').local_pref == 100


def test_path_without_the_drain_number_is_advertised_first():
    # R hears of X by way of A1 and B, three AS numbers each. A2 is drained.
    net = Net(
        {'S': 65400, 'R': 65000, 'A1': 64600, 'A2': 64600}
        | {'B': 65300, 'Q': 65500, 'X': 65100},
        {'A1-A2': 1} | dict.fromkeys(('S-R', 'R-A1', 'A2-X', 'R-B', 'B-Q', 'Q-X')),
        ('S', 'X'),
    )
    lab = Lab(net)
    assert lab.sent('R', 'S', 'X') == Path((65000, 64600, 65100))
    assert lab.run({0: 'drain A2'}) == (0, [])
    assert lab.sent('A1', 'R', 'X') == Path((64600, DRAINED, 65100))
    assert lab.sent('R', 'S', 'X') == Path((65000, 65300, 65500, 65100))
    # Both still carry traffic.
    rows = lab.sim.state.devices['R'].ribs[4].rows_of(c.ClientId('bgp'))
    (route,) = [row for row in rows if row.prefix[0] == lab.address['X']]
    assert {hop.interface for hop in route.nexthops} == {'A1', 'B'}


def test_names_do_not_decide_between_equal_paths():
    # M hears two equal paths to X. Only their AS numbers differ.
    for first, second in (('A', 'B'), ('B', 'A')):
        asn = {'S': 65000, 'M': 65010, first: 65020, second: 65030, 'X': 65100}
        links = dict.fromkeys(('S-M', f'M-{first}', f'M-{second}', 'A-X', 'B-X'))
        for order in (sorted(asn), sorted(asn, reverse=True)):
            lab = Lab(Net({name: asn[name] for name in order}, links, ('S', 'X')))
            assert lab.sent('M', 'S', 'X') == Path((65010, 65020, 65100))


def test_callbacks_read_only_their_own_router(monkeypatch):
    lab = Lab(BACKBONE)
    guard(monkeypatch, lab.sim)
    lab.links['E1-X'].fail()
    lab.sim.run_until(200)
    lab.sim.agents.reset_agent('E2', 'bgp')
    lab.sim.run_until(500)
    assert lab.sim.agents.active is None
    monkeypatch.undo()
    assert lab.sent('E2', 'R', 'X') == Path((65100,), next_hop=lab.address['E2'])
    assert lab.run({}, until=600)[1][-1][1] < 200


def test_lost_update_stops_the_run():
    class ShortQueue(BgpAgent):
        def __init__(self, config):
            super().__init__(config)
            limited = replace(self.config, queue_limit=1)
            object.__setattr__(self, 'config', limited)

    net = BACKBONE.but(without=['P2-E2', 'E2-X'])
    lab = Lab(net, agents={'E1': ShortQueue})
    # R is cut off and its session waits, while X comes and goes.
    events = {0: 'cut R-P1 R-P2', 100: 'cut E1-X', 200: 'mend E1-X'}
    with pytest.raises(AgentBatchError, match='E1: too many BGP messages wait'):
        lab.run(events)


@pytest.mark.parametrize(
    'fields, message',
    [
        ({'asn': 0}, 'asn must be a whole number'),
        ({'asn': True}, 'asn must be a whole number'),
        ({'drain_asn': 1 << 32}, 'drain_asn must be a whole number'),
        ({'asn': DRAINED}, 'drain_asn must differ'),
        ({'mesh': (1,)}, 'not this one'),
        ({'ports': ('p', 'p')}, 'repeat a peer'),
    ],
)
def test_invalid_config(fields, message):
    with pytest.raises(ValueError, match=message):
        BgpConfig(**{'asn': 65000, 'loopback': 1, **fields})


@pytest.mark.parametrize('value', [-1, True, 1.0])
def test_invalid_prepend(value):
    net = Network()
    a, b = net.add_device('a'), net.add_device('b')
    net.add_p2p(a, 'p', b, 'p', unnumbered=True)
    for target in (a, a.interface('p')):
        with pytest.raises(ValueError, match='as_path_prepend'):
            target.configure(as_path_prepend=value)


@pytest.mark.parametrize('delays', [(1, 40), (40, 1), (1, 1)])
def test_first_external_connection_survives(delays):
    lab = Lab(PAIR, delays={'A-B': delays})
    a = lab.state('A').sessions['B']
    b = lab.state('B').sessions['A']
    assert a.connection == b.connection
    assert a.since == b.since == -1000 + min(delays)
    assert len(lab.sim.state.transport.connections) == 1
