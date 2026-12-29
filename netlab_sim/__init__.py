"""NetLab-Sim answers NetLab-Model time questions.

The public interface is the module ``netlab_sim.frontend`` (``run``,
``TimeRuns``, ``RunRange``, ``check_request``, ``RunRefused``, ``Outputs``, ``GateRequest``,
``ControllerRequest`` and ``open_r_timers``), the module ``netlab_sim.bgp``
with the rules for paths and whole units that a static solver shares, and
the ``netlab-sim run`` command. Modules whose names start with an
underscore are the implementation and may change without notice.
"""
