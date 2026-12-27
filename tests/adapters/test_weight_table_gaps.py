"""A weight table that leaves out a router, a next hop or an unused link."""

import pytest

from tests.adapters.test_model_frontend import (
    model_document,
    n,
    terminal_loads,
    time_runs,
    with_fault,
)


def weighted(entries, cut=None):
    """Send 8 units from A to D; `entries` maps a sender and a link to a weight."""
    doc = model_document(
        demands={'d': {'source': 'A', 'destination': 'D', 'rate': 8}}, horizon=1
    )
    doc['domains']['net']['forwarding'].update(
        allocation='weighted',
        edge_weights='split',
        weights={
            'split': {
                'entries': [
                    {'router': router, 'link': link, 'value': value}
                    for (router, link), value in entries.items()
                ]
            }
        },
    )
    return doc if cut is None else with_fault(doc, cut)


def loads(doc):
    return terminal_loads(n.ask(n.build_model(doc), 'time'))[-1]


def refusal(doc):
    with pytest.raises(n.Refused) as error:
        time_runs(n.ask(n.build_model(doc), 'time'))
    (item,) = error.value.refusals
    assert item.places[0].key_path[-2:] == ('weights', 'split')
    return item


def test_a_router_without_entries_splits_equally():
    sent = loads(weighted({('A', 'A-B'): 3, ('A', 'A-C'): 1}))
    assert (sent['A-B', 'A', 'B'], sent['A-C', 'A', 'C']) == (6, 2)
    assert (sent['B-D', 'B', 'D'], sent['C-D', 'C', 'D']) == (6, 2)
    sent = loads(weighted({('B', 'B-D'): 5}))
    assert (sent['A-B', 'A', 'B'], sent['A-C', 'A', 'C']) == (4, 4)


def test_a_next_hop_without_an_entry_is_refused():
    item = refusal(weighted({('A', 'A-B'): 3}))
    assert item.rule == 'rule-refused'
    assert item.elements == ('A', 'A-C (A, C)')
    assert item.message == (
        "router 'A' has weights but none for its next hop 'A-C' at 0 s. Write one"
    )


def test_a_failure_can_make_the_next_hop():
    doc = weighted({('A', 'A-B'): 3})
    doc['network']['links']['A-C']['metric'] = 2
    assert loads(doc)['A-B', 'A', 'B'] == 8
    # A installs the route through C one FIB update after the cut.
    item = refusal(with_fault(doc, 'A-B'))
    assert item.message == (
        "router 'A' has weights but none for its next hop 'A-C' at 1/20 s "
        "with 'A-B' failed. Write one"
    )


def test_a_transient_loop_uses_the_link_back():
    # B never sends to A in a settled network, so its entry can stay out.
    entries = {('A', 'A-B'): 1, ('A', 'A-C'): 1, ('B', 'B-D'): 1}
    assert loads(weighted(entries, 'B-D'))['A-C', 'A', 'C'] == 8
    # A faster B sends to A while A still sends to B.
    doc = weighted(entries, 'B-D')
    doc['network']['nodes']['B']['fib_update_time'] = 0.01
    item = refusal(doc)
    assert "'B' has weights but none for its next hop 'A-B' at 1/100 s" in item.message


def test_zero_weights_are_local_to_the_router():
    entries = {('A', 'A-B'): 1, ('A', 'A-C'): 1, ('B', 'B-D'): 0, ('B', 'A-B'): 0}
    sent = loads(weighted(entries))
    assert (sent['A-B', 'A', 'B'], sent['A-C', 'A', 'C']) == (4, 4)
    assert not sent.get(('B-D', 'B', 'D'))
    assert sent['C-D', 'C', 'D'] == 4
    entries['A', 'A-C'] = 0
    sent = loads(weighted(entries))
    assert sent['A-B', 'A', 'B'] == 8
    assert not sent.get(('B-D', 'B', 'D'))
    assert not sent.get(('A-C', 'A', 'C'))
    entries['A', 'A-B'] = 0
    assert not any(loads(weighted(entries)).values())


def test_a_zero_next_hop_does_not_reach_a_downstream_gap():
    entries = {('A', 'A-B'): 0, ('A', 'A-C'): 1, ('B', 'A-B'): 1}
    sent = loads(weighted(entries))
    assert sent['C-D', 'C', 'D'] == 8


def drained(entries, delay):
    """Drain C at the start, with every other delay zero."""
    doc = weighted(entries)
    for node in doc['network']['nodes'].values():
        node['fib_update_time'] = delay
    doc['domains']['net']['drain'] = {'soft': {'metric': 50}}
    doc['maintenance'] = {
        'work': {
            'select': {'nodes': ['C']},
            'phases': [{'drain': 'soft'}],
            'duration': 2,
        }
    }
    doc['questions']['time']['maintenance'] = {'work': {'any': 1}}
    return doc


@pytest.mark.parametrize('value', [None, 0])
def test_a_next_hop_that_lasts_no_time_needs_no_weight(value):
    # The table that settled routing starts from has A-C until the drain at 0.
    entries = {('A', 'A-B'): 1}
    if value is not None:
        entries['A', 'A-C'] = value
    sent = loads(drained(entries, 0))
    assert sent['A-B', 'A', 'B'] == 8
    assert not sent.get(('A-C', 'A', 'C'))
    # With a slower FIB, only a missing entry for A-C is refused.
    if value is None:
        item = refusal(drained(entries, 0.02))
        assert "next hop 'A-C' at 0 s" in item.message
    else:
        assert loads(drained(entries, 0.02))['A-B', 'A', 'B'] == 8
