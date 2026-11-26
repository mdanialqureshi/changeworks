"""`changeworks replay`: one work item through the stages, locally.

DESIGN §6 "Replay path": the real Lambda handlers, the real job code and
the real state machine definition, with no AWS account and no network.

- :mod:`.interpreter` walks ``pipeline/asl.py``'s definition (Task,
  Choice, Pass, Wait, Succeed and ``.waitForTaskToken``).
- :mod:`.world` is GitHub: the recorded responses in
  ``tests/fixtures/github`` as templates, backed by a local git
  repository so trees and SHAs are real.
- :mod:`.jobs` plays the Actions runs with the job modules themselves
  (``think``, ``prepare``, ``verify``, ``report``), the scripted engine
  and ``ScriptedModel``.
- :mod:`.script` loads a replay script (``scripts/W-*.toml``): the
  issue, the base files, and how each model, job, person and CI answers.
- :mod:`.runner` wires them together and prints each state visited.
"""
