# Detached queries and interface identity

`nht.local_context(dev: DeviceState) -> LocalContext` implements the
`ResolutionContext` protocol, including `interface_generation(name)`. Its frozen
records contain projected interface generations/effective AF usability, local
RIBs, neighbors/peer MACs, config, FIBs, outcomes, epochs and local policies.
They retain no root, DeviceState, handle, raw carrier/link endpoints or callback.

`NhtClient.register(key)` returns a key bound to the current interface
generation for a scoped request. A retained registration never switches
to a replacement interface with the same name. Use the returned key with
`result` and `unregister`. An unbound key never matches a scoped registration,
even if only one generation exists. An unbound one-shot query uses the
current interface.

The [context tests](../../tests/model/test_nht_context.py) check replacement,
stale registrations and unbound lookups. The [agent tests](../../tests/model/test_nht_agent.py)
exercise publication through the runtime.
