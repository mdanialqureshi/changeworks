# Capstone brief · my factory

One or two sentences after each `Mine:`, in your own words. The defense
of Day 31 starts from this file: write what is true at `factory-rc1`,
not what you hope to build.

1. Problem and user. Who sends the factory a request, and what do they
   get back?
   Mine: A support person files a request in plain words. They get a
   checked change on main of the practice repository, or the reason it
   stopped and who decides next.
2. What it does today. The stages, and who decides each one (paste
   nothing: say it).
   Mine: Intake and verify are code. Triage, spec, implement and review
   are model stages, played here by kit scripts. A person approves each
   spec and releases high risk, and medium until the level is earned.
3. The numbers I will report. Which measures of the final benchmark
   (Day 29), and how each is written (k/n with its interval, and the
   kind of evidence). Name the measures; their values do not exist yet.
   Mine: as labeled, escapes and false stops of the sealed list, each
   k/n with its 95% interval, labeled replay.
4. What is frozen. The tag, the record, and what the record covers.
   Mine: the commit tagged factory-rc1. reports/factory-freeze.json has
   the SHA-256 of src/, factory.toml, harness.toml, the rubrics, the
   kit's files a factory reads, and the sealed list's published line.
5. My route on Day 30, from the kit's RUNBOOK.md: manual, live or
   replay for my own repository, and why.
   Mine: manual. No model runs unless I start it, and the factory checks
   my change as it checks a script's.
6. What I will not claim, and why not.
   Mine: that a model would do as well as the scripts, or that the
   level earned trust. Every run is a replay, and the history is a file
   nobody signs.
