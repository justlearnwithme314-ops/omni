---
name: debug
description: Find the root cause of a bug, crash, failing test or wrong behaviour by reproducing it, narrowing it down and proving the cause before fixing it. Use when something is broken, a test fails, an error appears, or behaviour does not match what is expected.
---

# Debugging

Do not guess-and-patch. Reproduce, narrow down, prove the cause, then make the smallest fix and show it works.

## 1. Reproduce

- Get the exact failure: the error text and stack trace, the failing test name, or the steps and the observed vs
  expected result. Ask for missing facts only if you cannot find them yourself.
- Reproduce it with the shortest command you can (one test, a tiny script, a single game scene or level). Save the
  command: you will run it again after the fix.
- If it does not reproduce, find out what differs (inputs, config, OS, versions, timing, data on disk).

## 2. Narrow down

- Read the stack trace from the top frame in the project's own code, not the library frames.
- Form one hypothesis at a time and pick the cheapest check that could disprove it: a print/log line, an assertion,
  a debugger breakpoint, a smaller input.
- For regressions, `git log -p` on the suspect files, or `git bisect run <repro command>` to find the commit.
- For intermittent failures, look for shared state, ordering, timing, uninitialised data, and floating-point drift;
  run the repro in a loop to measure how often it fails.
- Remove temporary logging once you are done.

## 3. Prove the cause

State the cause as a chain: input -> code path (file:line) -> wrong state -> symptom. You should be able to make the
bug appear and disappear on purpose.

## 4. Fix

- Fix the cause, not the symptom (no catching and ignoring the exception, no special-casing the one failing input).
- Add or update a test that fails without the fix and passes with it, where the project has tests.
- Run the repro command and the related tests.

## 5. Report

Cause (one or two sentences with file:line), the fix, how you verified it, and anything related you noticed but did
not change.
