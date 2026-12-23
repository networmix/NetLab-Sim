"""One domain with standalone Open/R or BGP over Open/R. Times in ms."""

import pytest

from tests.adapters.test_bgp_questions import BACKBONE, Net, document, losses, n, solve

pytestmark = pytest.mark.skipif(
    not hasattr(n.TimeRequest, 'open_r_timers'), reason='requires Model with Open/R'
)


def standalone(net, outages, *, drains=(), horizon=3000, **timers):
    doc = document(net, outages, drains=drains, horizon=horizon)
    domain = doc['domains']['net']
    domain.update(forwarding={'routing': 'open_r', 'admission': 'none'}, **timers)
    domain['drain'] = {'soft': {'metric': 100}}
    del domain['decision_delay']
    for node in doc['network']['nodes'].values():
        del node['asn']
    return doc


TRIANGLE = Net(dict.fromkeys('SAD', 1), {'S-D': 1, 'S-A': 2, 'A-D': 2}, ('S', 'D'))


def test_port_change_waits_for_the_debounced_table():
    # Report at 20, publish at 21. The other end's publication arrives via
    # A at 23. Decision doubles its wait to 20. Install at 43+50.
    doc = standalone(TRIANGLE, {'S-D': 0})
    assert losses(solve(doc)) == (80 * 93, [(0, 93, 'down')])
    doc['domains']['net']['debounce_max'] = 10
    assert losses(solve(doc)) == (80 * 81, [(0, 81, 'down')])
    doc['domains']['net']['forwarding']['routing'] = 'shortest_paths'
    assert losses(solve(doc)) == (80 * 80, [(0, 80, 'down')])


def test_second_failure_reschedules_decision():
    net = Net({'S': 1, 'D': 1}, {'S-D': 1, 'S-D-b': 2, 'S-D-c': 3}, ('S', 'D'))
    doc = standalone(net, {'S-D': 0, 'S-D-b': 5})
    # Delay the far end's reports so only the two local changes matter.
    doc['network']['nodes']['D']['detection_time'] = 200
    assert losses(solve(doc)) == (80 * 96, [(0, 96, 'down')])


def test_partial_convergence_causes_a_microloop():
    net = Net(dict.fromkeys('SAD', 1), {'S-A': 1, 'A-D': 1, 'S-D': 4}, ('S', 'D'))
    doc = standalone(net, {'A-D': 0})
    doc['network']['nodes']['D']['detection_time'] = 200
    doc['network']['links']['S-A']['delay'] = 5
    assert losses(solve(doc)) == (80 * 86, [(0, 81, 'down'), (81, 86, 'loop')])


def test_soft_drain_shares_the_adjacency_throttle():
    doc = standalone(TRIANGLE, {'S-D': 300}, drains=['S-D'])
    # 600 ms of maintenance ends before the 1 s publication deadline.
    assert losses(solve(doc))[0] == 80 * 93
    doc['domains']['net']['adjacency_delay'] = 100
    assert losses(solve(doc)) == (0, [])


def test_metric_reversion_preserves_the_first_publication_deadline():
    doc = standalone(TRIANGLE, {'S-D': 1500}, drains=['S-D'])
    work = doc['maintenance']['work-S-D']
    doc['maintenance']['again'] = dict(
        work, duration=2000, windows=[{'start': 900, 'end': 2900}]
    )
    doc['questions']['time']['maintenance'].append('again')
    # The metric reverts at 600. The timer from 0 still publishes at 1000,
    # in time to divert traffic before the cut.
    assert losses(solve(doc)) == (0, [])


def test_fast_return_uses_the_held_route_until_deletion():
    net = Net({'S': 1, 'D': 1}, {'S-D': 1}, ('S', 'D'))
    doc = standalone(net, {'S-D': (0, 1000), 'S': (500, 510)}, horizon=200000)
    # The port carries the old route from repair until the withdrawal
    # reaches the FIB. Only the withdrawal at 1031 starts the 50 ms window.
    # The pause does not double the original 60 s penalty.
    assert losses(solve(doc)) == (
        4919360,
        [(0, 500, 'down'), (510, 1000, 'down'), (1081, 61583, 'no_route')],
    )


def test_restart_with_port_already_down():
    net = Net(dict.fromkeys('SAD', 1), {'S-A': 1, 'S-D': 1}, ('S', 'D'))
    doc = standalone(net, {'S-D': (0, 41000), 'S': (500, 40000)}, horizon=200000)
    # The route survives the port loss until S stops. A notices the stop,
    # so S restarts without a route. D's original backoff expires at 60020.
    assert losses(solve(doc)) == (
        1766640,
        [(0, 500, 'down'), (40000, 61583, 'no_route')],
    )


def test_heartbeat_expiry_and_backoff_are_domain_timers():
    doc = standalone(TRIANGLE, {'S-D': 0}, hold_time=90)
    for node in doc['network']['nodes'].values():
        node['detection_time'] = 500
    assert losses(solve(doc))[0] == 80 * (90 + 2 + 20 + 50)
    net = Net({'S': 1, 'D': 1}, {'S-D': 1}, ('S', 'D'))
    doc = standalone(net, {'S-D': (0, 100)}, route_delete_delay=0)
    study = solve(doc)
    assert losses(study)[0] == 80 * 3000
    assert study.runs[-1].run['status'] == 'deadline_exceeded'
    doc['domains']['net'].update(
        linkflap_initial_backoff=0,
        linkflap_max_backoff=0,
        fastinit_hello_time=10,
        link_up_delay=0,
        adjacency_delay=0,
    )
    assert losses(solve(doc))[0] < 80 * 200


def test_bgp_tracks_the_failed_exit():
    doc = document(BACKBONE, {'E1': 0}, horizon=3000)
    doc['domains']['net']['forwarding']['igp'] = 'open_r'
    # The local port fails at 20, but E1 stays in Open/R until its delayed
    # withdrawal. R can install a route via E2 at 1042 + 50.
    assert losses(solve(doc)) == (87360, [(0, 1092, 'down')])
    doc['questions']['time']['horizon'] = 500
    assert solve(doc).runs[-1].run['status'] == 'deadline_exceeded'
    doc['domains']['net']['route_delete_delay'] = 0
    assert solve(doc).runs[-1].run['status'] == 'converged'


def test_unfinished_decision_is_an_incomplete_baseline():
    doc = standalone(TRIANGLE, {}, spf_delay=4000000)
    assert solve(doc).runs[-1].run['status'] == 'incomplete_baseline'


@pytest.mark.parametrize('target', ['S-D', 'A', 'S-A', 'D'])
def test_local_faults_with_no_protocol_wait(target):
    doc = standalone(
        TRIANGLE, {target: 0}, spf_delay=0, route_delete_delay=0, link_down_delay=0
    )
    for node in doc['network']['nodes'].values():
        node['fib_update_time'] = 0
    actual = losses(solve(doc))
    doc['domains']['net']['forwarding']['routing'] = 'shortest_paths'
    assert actual == losses(solve(doc))


def test_recovery_after_node_restart_and_second_cut():
    doc = standalone(
        TRIANGLE,
        {'D': (0, 100), 'S-D': 500},
        linkflap_initial_backoff=0,
        fastinit_hello_time=10,
        link_up_delay=0,
        adjacency_delay=0,
        route_delete_delay=0,
    )
    study = solve(doc)
    assert study.runs[-1].run['status'] == 'converged'
    _, spans = losses(study)
    assert spans[-1] == (500, 593, 'down')
    assert all(end < 300 for _, end, _ in spans[:-1])


def test_late_reverse_withdrawal_does_not_start_a_new_debounce():
    # The first SPF at 31 has removed S-D. D's report at 48 (45+1+2)
    # changes no bidirectional edge. Losing S-A at 53 starts a fresh 10 ms.
    net = Net(
        dict.fromkeys('SABD', 1),
        {'S-D': 1, 'S-A': 2, 'A-D': 2, 'S-B': 3, 'B-D': 3},
        ('S', 'D'),
    )
    doc = standalone(net, {'S-D': 0, 'S-A': 32})
    for node in doc['network']['nodes'].values():
        node['fib_update_time'] = 0
    doc['network']['nodes']['D']['detection_time'] = 45
    doc['network']['nodes']['A']['detection_time'] = 200
    assert losses(solve(doc)) == (80 * 62, [(0, 31, 'down'), (32, 63, 'down')])


@pytest.mark.parametrize('field', ['hello_time', 'linkflap_max_backoff'])
def test_invalid_timer_pair_locates_the_written_override(field):
    doc = standalone(TRIANGLE, {}, **{field: 10})
    with pytest.raises(n.Refused, match=field) as error:
        solve(doc)
    assert error.value.refusals[0].places[0].key_path[-1] == field


def test_asymmetric_cost_avoids_the_direct_link_in_both_directions():
    doc = standalone(TRIANGLE, {'S-D': 0})
    doc['network']['links']['S-D']['metric'] = {'S': 1, 'D': 9}
    assert losses(solve(doc)) == (0, [])
    doc['domains']['net']['forwarding']['routing'] = 'shortest_paths'
    assert losses(solve(doc))[0] == 80 * 80


@pytest.mark.parametrize('igp,install', [('shortest_paths', 80), ('open_r', 94)])
@pytest.mark.parametrize('repair', [False, True])
def test_local_repair_shrinks_the_group_before_igp_replaces_it(igp, install, repair):
    net = Net(
        dict.fromkeys('SABE', 65000) | {'X': 65001},
        {'S-A': 1, 'S-B': 1, 'A-E': 1, 'B-E': 1, 'E-X': None},
        ('S', 'X'),
    )
    doc = document(
        net, {'S-A': 0}, nodes={'S': {'local_repair': repair}}, decision_delay=200
    )
    doc['domains']['net']['forwarding']['igp'] = igp
    # The cost to E stays the same. Without repair, half the traffic is
    # lost until the new IGP group is installed, well before BGP could act.
    end = 20 if repair else install
    assert losses(solve(doc)) == (40 * end, [(0, end, 'down')])


@pytest.mark.parametrize('igp,end', [('shortest_paths', 80), ('open_r', 93)])
def test_bgp_uses_replacement_igp_route_before_its_next_decision(igp, end):
    doc = document(BACKBONE, {'P1-E1': 0}, decision_delay=200)
    doc['domains']['net']['forwarding']['igp'] = igp
    assert losses(solve(doc)) == (80 * end, [(0, end, 'down')])


@pytest.mark.parametrize('igp', ['shortest_paths', 'open_r'])
def test_external_peer_follows_the_direct_port(igp):
    doc = document(BACKBONE, {'E1-X': 0})
    doc['domains']['net']['forwarding']['igp'] = igp
    assert losses(solve(doc)) == (7280, [(0, 80, 'down'), (80, 91, 'loop')])


@pytest.mark.parametrize('start,cut,volume', [(61100, 61800, 7440), (60600, 61200, 0)])
def test_loss_of_pending_neighbour_flushes_publication(start, cut, volume):
    # LinkMonitor.cpp:623-636,840-850. S-X returns at 60522, then
    # disappears before publication. Flush a pending S-D drain at 60821
    # or start a fresh timer if the drain comes later.
    net = TRIANGLE.but({'X': 1}, {'S-X': 1})
    doc = standalone(net, {'S-X': (0, 100), 'S-D': cut}, drains=['S-D'], horizon=64000)
    doc['questions']['time']['outages'].append(
        {'failures': 'S-X', 'start': 60800, 'end': 64000}
    )
    doc['maintenance']['work-S-D'].update(
        duration=63900 - start, windows=[{'start': start, 'end': 63900}]
    )
    assert losses(solve(doc))[0] == volume


def test_port_falls_while_router_is_off():
    net = Net(dict.fromkeys('SAD', 1), {'S-A': 1, 'S-D': 1}, ('S', 'D'))
    doc = standalone(net, {'S-D': (30000, 41000), 'S': (500, 40000)}, horizon=200000)
    # D noticed S at 520. S starts with a down port and adds no backoff.
    assert losses(solve(doc)) == (1766640, [(40000, 62083, 'no_route')])


@pytest.mark.parametrize('detect', [5, 19, 20, 21])
def test_external_report_cannot_hide_igp_detection(detect):
    # X is outside the AS. Its report cannot withdraw E1's internal links.
    doc = document(
        BACKBONE, {'E1': 0}, nodes={'X': {'detection_time': detect}}, horizon=3000
    )
    assert losses(solve(doc)) == (6400, [(0, 80, 'down')])


@pytest.mark.parametrize('detect', [20, 200])
def test_third_neighbour_cannot_report_a_remote_link(detect):
    net = Net(
        dict.fromkeys('SNTBQ', 1),
        {'S-N': 1, 'N-T': 1, 'S-B': 2, 'B-T': 2, 'N-Q': 1},
        ('S', 'T'),
    )
    doc = standalone(net, {'N': 0})
    doc['domains']['net']['forwarding']['routing'] = 'shortest_paths'
    for name, node in doc['network']['nodes'].items():
        node['detection_time'] = detect if name == 'Q' else 200
    # S detects the fault at 200. Only then can SPF and installation begin.
    assert losses(solve(doc)) == (20800, [(0, 260, 'down')])


@pytest.mark.parametrize('back', [1005, 1010, 1030])
def test_return_of_unrelated_port_cannot_start_installation(back):
    net = TRIANGLE.but({'X': 1}, {'S-X': 1})
    doc = standalone(net, {'S-X': (100, back), 'S-D': 1000})
    # X stays in the published table. The first new route is ready at 1043.
    assert losses(solve(doc)) == (7440, [(1000, 1093, 'down')])
