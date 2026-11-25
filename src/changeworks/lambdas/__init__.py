"""Lambda entry points: one module per function, each a thin handler.

The handler named in `infra/stack.py` is `changeworks.lambdas.<role>.handler`.
Decision logic lives in `changeworks.stages`, `state` and `gates`; a
handler reads its environment, builds clients, calls one function, and
returns keys only (DESIGN §2.1 "State carries keys only").
"""
