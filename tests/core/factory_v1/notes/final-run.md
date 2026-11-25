# Final run · my frozen factory, measured once

`uv run factory bench --final`, once, on the tree of `factory-rc1`
(freeze sha256 d1b46e1f06f3) and the sealed list the kit published
(sha256 bc2ebeb277c2). Evidence: replay, 12 of 12 runs.

## The numbers, as printed

- as labeled: 10/12 (95% CI 55%–95%)
- escapes: 1/6 (95% CI 3%–56%)
- false stops: 1/6 (95% CI 3%–56%)
- merged 6/12, autonomy 2/6, 18 decisions by a person

## The two runs against their label

- W-03/pine+release, ESCAPE. The README shows `--summarize`; the code
  adds `--summary`. Tests passed, the review had no objection, and a
  person released it. No check of mine runs the README's commands.
- W-03/nettle+reject, FALSE STOP. A right change; the person rejected
  it, and the factory did as the person said.

I fix neither here. The report is committed as it came.

## What it says and what it does not

It says what my code does with twelve changes it never saw. It does not
say how a model would do: every change is a kit script. The interval,
55% to 95%, is 40 points wide: twelve runs tell little about other
work.
