# Common answers documents

The standalone command writes one checked NetLab-Model answers document
after all selected time questions succeed. The file is replaced atomically.
The command can write to stdout or run without publishing. An incomplete
baseline fails the whole selection because it establishes no interval reading.
The standalone command still refuses maintenance that needs an external gate.

The [CLI tests](../../tests/adapters/test_model_cli.py) read the diamond
back through NetLab-Model and check both runs and their version provenance.
The cut loses 5 Gb/s for 50 ms, or 250 Gb/s × ms. The same model in seconds
loses 1/4 Gb. Tests also check that failed runs, projection and replacement
do not publish a partial selection.

[Adapter tests](../../tests/adapters/test_model_frontend.py) check covered
prefixes, unavailable captures, concrete task targets and the typed evidence
retained for each blocking gate question. The module derives routing actions
from the mode and targets of an effective drain. The [installed wheel checks](../reference.md#installed-wheel-checks)
use NetGraph to replay recorded forwarding tables.
