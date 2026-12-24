# Bug: points can be lost or restored when two updates overlap

**Status:** Draft · **Priority:** High · **Last updated:** 2026-12-23
**Implement with:** `points-without-workout.md` (same lines)

## Problem

Scores can end up wrong, with no error. For example, a user with 500 points logs a gym workout just
as the weekly reset runs. They start the new week with 650 points instead of 150.

## Cause

Four views in `fitness/views.py` read the score, add to it in Python, and write it back:
`add_gym_api_jwt`, `add_cardio_api_jwt`, `add_sport` and `add_booze`.

```python
user.profile.score += score
user.profile.save()
```

Anything that changes the score between the read and the write is overwritten. The Celery worker does
this during the weekly reset and when it awards photo bonuses. `save()` also writes every other
profile field, so it can undo a bio edit too.

## Fix

Let the database do the addition, as `wearables/views.py` and `groups/tasks.py` already do:

```python
Profile.objects.filter(user=user).update(score=F("score") + score)
```

Unlike the current code, this does nothing if the user has no profile. Call
`Profile.objects.get_or_create(user=user)` first so the points aren't lost.

Put this in one helper that all four views use.

## Tests

In `fitness/tests.py`, for each endpoint, make the score change after the user is loaded:

1. Patch `get_user_from_token` to return a user whose profile is already loaded with 500 points.
2. Before it returns, set the score to 0 in the database, like the weekly reset.
3. Check the final score is only the new workout's points. For gym, today's code gives 650, not 150.

Also check that a user without a profile gets one, with the right score.
