# Bug: a failed save still awards points

**Status:** Draft · **Priority:** High · **Last updated:** 2026-12-23
**Implement with:** `score-lost-updates.md` (same lines)

## Problem

If saving a workout fails, the user sees an error but keeps the points. Each retry adds more. The
most likely trigger is a photo upload failing, because Cloudinary is called during the save.

## Cause

`add_gym_api_jwt`, `add_cardio_api_jwt`, `add_sport` and `add_booze` in `fitness/views.py` save the
points first and the workout second, with nothing tying the two together.

## Fix

Save both in one transaction, so either both happen or neither does. Save the workout first:

```python
with transaction.atomic():
    obj.score = score
    obj.save()
    Profile.objects.filter(user=user).update(score=F("score") + score)
```

The order matters. Updating the score locks the profile row until the transaction ends. Doing it
last means the lock isn't held while the photo uploads.

Keep `verify_workout_image.delay(...)` after the block. Inside it, Celery could look for the workout
before it has been committed.

## Tests

In `fitness/tests.py`, for each endpoint:

- When the workout's `save` raises an error, the score doesn't change and no workout exists.
- When the score update raises an error, no workout exists.
- A normal save creates one workout and adds its points once.
