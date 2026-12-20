# Failure sources and serial studies

A native `Simulation` uses a shared lease registry for failures. Releasing
one lease cannot undo another active lease on the same element. Repeated
release of a consumed token has no effect. If a staged change fails, the
registry follows the committed network state, including when an observer
raises after publication.

`Study.iterations` accepts only `parallelism=1`. Each case starts from a
fork of the converged network. `Study.process` applies a schedule or a
renewal process over one [observation window](c5-study-windows.md).

The [failure tests](../../tests/runtime/test_failures.py) cover overlapping
leases, rejected changes and initially disabled entities. The
[study tests](../../tests/runtime/test_study.py) check deterministic results
and exports.
