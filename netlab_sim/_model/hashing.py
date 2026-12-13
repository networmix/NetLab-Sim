"""Load balancers: keyed BLAKE2b over selected flow-key fields and RFC 2992
region selection over the 64-bit hash space.

FLUID placement uses ideal rational shares; HASH placement and probes use
``select``. The two differ only by the integer rounding of region
boundaries documented in ``select_region``.

``FlowKey.from_packet`` keeps the outer IP fields (including Next Header
43 when an SRH is present) and extracts ports through the SRH only when
it leads to transport. It never hashes inner-IP fields directly; at the
headend ``flow_label_for`` carries inner-flow entropy into the outer label.
"""

from __future__ import annotations

import hashlib
import struct
from enum import IntEnum
from typing import NoReturn

from netlab_sim._model.packets import FlowKey
from netlab_sim._model.state import record

FIELD_SRC = 1
FIELD_DST = 2
FIELD_PROTO = 4
FIELD_SPORT = 8
FIELD_DPORT = 16
FIELD_FLOW_LABEL = 32

L3 = FIELD_SRC | FIELD_DST | FIELD_PROTO
L3_L4 = L3 | FIELD_SPORT | FIELD_DPORT
L3_L4_LABEL = L3_L4 | FIELD_FLOW_LABEL


class BalancerKind(IntEnum):
    ECMP = 1
    AGGREGATE_PORT = 2


_PERSON = {BalancerKind.ECMP: b'ecmp', BalancerKind.AGGREGATE_PORT: b'lag'}
_SPACE = 1 << 64


@record
class LoadBalancer:
    kind: int = BalancerKind.ECMP
    ipv4_fields: int = L3_L4
    ipv6_fields: int = L3_L4_LABEL
    seed: int = 0

    def hashed_bytes(self, key: FlowKey) -> bytes:
        af = key.af
        if not isinstance(af, int) or (af != 4 and af != 6):
            raise ValueError(f'hash key: address family must be 4 or 6, got {af!r}')
        fields = self.ipv4_fields if af == 4 else self.ipv6_fields
        return struct.pack(
            '>BQQBHHI',
            key.af,
            (key.src & ((1 << 64) - 1)) ^ (key.src >> 64) if fields & FIELD_SRC else 0,
            (key.dst & ((1 << 64) - 1)) ^ (key.dst >> 64) if fields & FIELD_DST else 0,
            key.proto if fields & FIELD_PROTO else 0,
            key.sport if fields & FIELD_SPORT else 0,
            key.dport if fields & FIELD_DPORT else 0,
            key.flow_label if fields & FIELD_FLOW_LABEL else 0,
        )

    def hash(self, key: FlowKey) -> int:
        return flow_hash(
            self.hashed_bytes(key), self.seed, _PERSON[BalancerKind(self.kind)]
        )

    def select(self, key: FlowKey, weights: tuple[int, ...]) -> int:
        """Index of the member selected for *key* among integer *weights*."""
        return select_region(self.hash(key), weights)


def flow_hash(data: bytes, seed: int, person: bytes) -> int:
    """64-bit keyed BLAKE2b; stable across processes and platforms."""
    h = hashlib.blake2b(data, digest_size=8, key=seed.to_bytes(8, 'big'), person=person)
    return int.from_bytes(h.digest(), 'big')


def select_region(hash_value: int, weights: tuple[int, ...]) -> int:
    """RFC 2992 hash-threshold selection.

    The 2**64 hash space is divided into consecutive regions whose sizes
    are ``floor(2**64 * w_i / total)``; any remainder from rounding goes to
    the last member with a positive weight. Members with zero weight get no
    region. Weights are nonnegative whole numbers with a positive total.
    Next hops and segment lists check each weight's type where they are
    formed; per selection the built-in sum and min refuse only a negative,
    fractional or zero total, and a refusal walks the members to name one.
    """
    try:
        total, low = sum(weights), min(weights)
    except (TypeError, ValueError):
        _refuse_weights(weights)
    if type(total) is not int or low < 0 or not total:
        _refuse_weights(weights)
    if type(hash_value) is not int or not 0 <= hash_value < _SPACE:
        raise ValueError(f'hash: expected a 64-bit value, got {hash_value!r}')
    last = len(weights) - 1
    while not weights[last]:
        last -= 1
    boundary = 0
    for i in range(last):
        boundary += (_SPACE * weights[i]) // total
        if hash_value < boundary:
            return i
    return last


def _refuse_weights(weights: tuple[int, ...]) -> NoReturn:
    for i, w in enumerate(weights):
        if not isinstance(w, int) or w < 0:
            raise ValueError(
                f'weights[{i}]: expected a nonnegative whole number, got {w!r}'
            )
    raise ValueError(f'weights: expected a positive total, got {weights!r}')


FLOW_LABEL_SEED = 0
"""Seed of the one flow-label domain. Every headend uses it, so a flow keeps
its label whichever router encapsulates it; it is independent of the
per-device ECMP seeds."""


def flow_label_for(key: FlowKey) -> int:
    """20-bit flow label set at encapsulation (RFC 6437)."""
    return flow_hash(key.to_bytes(), FLOW_LABEL_SEED, b'flowlbl') & 0xFFFFF
