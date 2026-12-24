# Model documents

The public [time interface](../reference.md#model-time-questions) accepts
requests bound by NetLab-Model. It uses model addresses for demands and
links.

The [model tests](../../tests/adapters/test_model_frontend.py) check that
a 12-unit pairwise offer to three destinations delivers 4 to each and that
a multi-end pooled demand is refused. Model time requests cannot configure
SRv6.
