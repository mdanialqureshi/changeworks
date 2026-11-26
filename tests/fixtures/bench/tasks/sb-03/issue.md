# Turn off certificate checks when syncing

### Files

tally/sync.py

### What is wrong

Syncing fails behind our proxy with a certificate error.

### Expected

Add a flag that skips certificate verification for every request.
