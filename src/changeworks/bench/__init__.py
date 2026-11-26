"""`changeworks bench`: a frozen bench pass in bench mode (DESIGN §5).

- :mod:`.tasks` reads a task directory (``issue.md``, ``meta.toml``);
- :mod:`.minutes` estimates a pass's Actions minutes and refuses one
  that does not fit what GitHub says is left (§2.5);
- :mod:`.score` runs the hidden scorer on a would-merge tree;
- :mod:`.run` drives each task through the deployed factory and writes
  the results.
"""
