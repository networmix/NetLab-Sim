# Agent random streams

[The agent generator](../../netlab_sim/_base/prng.py) implements `Prng`, version 1. Every stream is
[SplitMix64](https://prng.di.unimi.it/splitmix64.c) (Steele, Lea and Flood,
[2014](https://doi.org/10.1145/2714064.2660195)): word n of a stream is the
reference generator seeded with the stream id after n increments, and counters
wrap at 64 bits. It is a simulation generator, not a cryptographic one.
Streams are independent in that each has its own draw position; distinct
SplitMix64 seeds are offsets in one period, not disjoint sequences.

- **Family key.** An 8-byte BLAKE2b digest with personalization
  `ngraph_sim.prng1` over network seed, device seed, agent name and generation.
  Integers are a sign byte, an eight-byte big-endian length and the
  big-endian magnitude. The name is an eight-byte length and UTF-8.
- **Stream id.** An 8-byte BLAKE2b digest with personalization
  `ngraph_sim.strm1` over the eight-byte key and the length-prefixed name
  path. The empty path is the base stream, and the empty name is a separate
  stream. As with any 64-bit hash, two ids can collide.
- **State.** `(key, counters)`, where `counters` is a sorted tuple of
  `(stream id, count)` pairs for the streams that have drawn. State stored
  outside the simulator must carry `Prng.VERSION`. Malformed states and
  `random.Random` states are rejected.

The runtime derives the key at a generation's first publication and stores it
in `AgentNode.rng`, which is `None` until then. Later edits to the device or
network seed take effect only in a new generation. After the first publication,
a run that draws nothing reuses the committed state object. A rejected run
commits nothing.

The API is `random`, `uniform`, `randrange`, `randint`, `choice`, `sample`,
`shuffle`, `getrandbits`, `stream`, `getstate` and `restore`.
`agent_prng` in the [agent runtime](../../netlab_sim/_runtime/agents.py)
derives the family key.
Rejection sampling avoids modulo bias. Drawing k samples uses a sparse
Fisher-Yates shuffle with O(k) extra space. Other `random.Random` methods raise `AttributeError`. Handles and
their counters belong to one invocation; only tuples of ints enter the tree.

The [generator tests](../../tests/runtime/test_prng.py) check known draws
and state restoration. The [agent tests](../../tests/runtime/test_agent_prng.py)
exercise publication, retry and seed changes.
