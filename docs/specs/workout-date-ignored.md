# Bug: the date chosen for a new workout is ignored

**Status:** Draft · **Priority:** High · **Last updated:** 2026-12-23
**Needed by:** `duplicate-workouts-on-retry.md` in the mobile repo

## Problem

The web app lets users pick a date and time when adding a workout, but every workout is saved with
the current time. Yesterday's run shows up as today's.

## Cause

The web app sends `date` to the add endpoints. `GymForm`, `CardioForm` and `SportForm` don't include
that field, so Django drops it without an error.

## Fix

**Backend:** in `add_gym_api_jwt`, `add_cardio_api_jwt` and `add_sport`, read an optional `date`:

| `date` | Result |
|---|---|
| Missing | Current time, as now |
| Valid ISO datetime | Saved |
| Invalid | 400 with a clear message |
| More than 5 minutes in the future | 400. The margin allows for phone clocks being slightly off |

`update_date` already parses dates, so move that into a shared helper and use it in both places. Then
moving a workout to a future date is rejected too.

**Web:** `Add_Workout/index.tsx` sends local time with no time zone, such as `2026-12-23T10:00:00`.
The server would read that as UTC, putting a 10:00 a.m. Pacific workout at 2:00 a.m. Send
`new Date(dateTime).toISOString()` instead.

**Release order: web first, then backend, then mobile.** The web change does nothing until the
backend uses the date. The other way round, every web workout is saved at the wrong time.

## Tests

- Each endpoint saves the date it is given, and uses the current time without one.
- `2026-12-23T10:00:00-08:00` is stored as 18:00 UTC.
- Invalid and future dates return 400, and no workout or points are created.

## Open question

A workout dated last week still adds points to *this* week. That is already true when a date is
changed later. Should old workouts count this week, or earn no points?
