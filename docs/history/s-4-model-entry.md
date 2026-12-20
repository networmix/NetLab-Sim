# Model documents and native studies

The public [time interface](../reference.md#model-time-questions) accepts
requests bound by NetLab-Model. It uses model addresses for demands and
links. An internal study takes a native `Network`, and its explicit cases
and schedules take native link and device IDs. `StudyResult.to_dict()`
returns a detached native snapshot, with flow rates in bit/s.

The [model tests](../../tests/adapters/test_model_frontend.py) check that
a 12-unit pairwise offer to three destinations delivers 4 to each and that
a multi-end pooled demand is refused. The [native study tests](../../tests/runtime/test_study.py)
check the snapshot, CSV export and failure sources. Native
[SRv6 studies](../../tests/runtime/test_study_srv6.py) can observe policy
state. Model time requests cannot configure SRv6.
