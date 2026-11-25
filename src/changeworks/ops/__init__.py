"""Operator commands behind the `changeworks` CLI (DESIGN §2.8).

Each module takes its AWS session and its command runner as arguments,
so the tests run with moto and fake runners, and nothing here reaches a
network unless the person typed the command.
"""
