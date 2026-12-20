# Package and command names

The distribution and command are both `netlab-sim`. The import name is
`netlab_sim`. The [package metadata](../../pyproject.toml) declares the
command and its optional `model` dependencies. The [command tests](../../tests/adapters/test_model_cli.py)
check the installed version in published answers.

The engine reads `NETLAB_SIM_DEBUG` for debugging. An opaque plugin type
declares `__netlab_sim_immutable__` to take responsibility for its own
immutability. These are internal simulator settings.
