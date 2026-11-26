# Usage page names a command that does not exist

### Files

docs/usage.md

### What is wrong

The usage page tells readers to run `tally sum 2 3`, but the command is
`tally add`.

### Expected

docs/usage.md shows `tally add 2 3`. No other file changes.
