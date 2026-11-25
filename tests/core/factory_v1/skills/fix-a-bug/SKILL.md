---
name: fix-a-bug
description: Use for a bug report. Reproduce it with a failing test first.
---
# Fix a bug

1. Read the code the report points at and the tests next to it. Change
   nothing yet.
2. Write one test that fails because of the bug. Name it after the
   behavior the report expects.
3. Run the tests. The new test must fail, and for the reason in the
   report. If it passes, you have not reproduced the bug: go back to 1.
4. Make the smallest change that turns the new test green. Leave code
   the report does not mention as it is.
5. Run all the tests. Nothing that passed before may fail now.
6. In your last message say what was wrong, what you changed and which
   test proves it.
