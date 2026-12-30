# ADR 003 — Deadlines in the working hours of the office that answers

**Status:** accepted
**Date:** 2026-12-30

## Context

Docket knew who did what and when, but not whether it was in time. The team answers from several
countries and promises answers in working hours. Afterhours, a sibling project, could do the
arithmetic (holidays, time zones, clock changes) on a file of tickets, but nobody works in a file.
This is the merge of the two.

## Decision

- A case can name the office that answers for it. Without one it has no deadline, and is counted as
  such. No ordinary Monday-to-Friday week is assumed: in Cairo that is wrong on Friday and Sunday.
- The deadline is stored when it is promised. What is left is worked out when somebody looks.
- Handing the case to another office keeps the deadline. Only an admin changes the promise, never
  on a finished case, and every change is an edit like any other. Opening a case again starts a new
  clock and writes the old deadline, with how it ended, into the history.
- "Due soon" counts working hours, because on Friday evening the clock on the wall misleads.
- The share of kept deadlines is never shown without the longest wait among them. Working hours
  can't show what the person waiting lives through.
- Holiday names and dates come from the `holidays` package. A year it doesn't cover is an error: it
  would answer "not a holiday" for every day.
- Times are subtracted in UTC. Python subtracts two times in the same zone by what the clock on the
  wall shows, which is an hour out when the clocks changed in between.

## Consequences

- Each request works out the state of every matching case. Counting days is quick enough for
  thousands of cases, which is the limit of the listing anyway (ADR 001).
- A case becomes late without a write, so no event announces it. The page asks again at the next
  deadline on screen, and at least every five minutes.

## What would change this

Offices that work nights or have lunch breaks. Then an office needs several stretches a day.
