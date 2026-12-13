"""Placement uses payload units; frame bytes are a separate measurement."""

import pytest

from netlab_sim._model.flows import FLUID, HASH
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network

G = 10**9


@pytest.mark.parametrize('mode', [FLUID, HASH])
def test_payload_fits_link_without_charging_headers(mode):
    net = Network()
    with net.batch():
        a = net.add_device('A')
        b = net.add_device('B')
        b.add_loopback('lo0', ipv4=['10.0.0.2/32'])
        link = net.add_p2p(a, 'eth0', b, 'eth0', unnumbered=True, speed=10 * G)
        net.add_source(oracle_igp)
        net.add_demand('d', 'A', '10.0.0.2', 10 * G, mode=mode)
    net.converge()

    report = net.placement
    edge = link.edge('A')
    assert report.demands['d'].delivered == 10 * G
    assert report.demands['d'].drops == ()
    assert (
        report.offered[edge] == report.carried[edge] == report.capacity[edge] == 10 * G
    )
    assert report.utilization(edge) == 1
    assert not report.oversubscribed()
    assert report.wire_offered[edge] == report.wire_carried[edge] == 10.34 * G
