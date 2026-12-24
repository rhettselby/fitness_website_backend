# Bug: logging a drink breaks the profile page

**Status:** Draft · **Priority:** Medium · **Last updated:** 2026-12-23

## Problem

Once a user has a `Booze` entry, `GET /api/profile/profile-jwt/` returns a 500 every time. Their
profile stops loading on both the web and mobile apps.

Neither app has a drinks form today, so this only affects users with entries added through the API.
Fix it before adding one.

## Cause

`viewpage_api_jwt` in `profile_page/views.py` reads `w.duration` for everything except `Gym`:

```python
"duration": w.duration if not isinstance(w, Gym) else None,
```

`Booze` has no `duration` field either, so this raises an `AttributeError`.

## Fix

```python
"duration": getattr(w, "duration", None),
```

This also covers any future workout type without a duration.

## Tests

Add to `profile_page/tests.py`, which is empty today:

- A user with one workout of each type gets a 200.
- The booze and gym entries have `duration: null`, and cardio and sport keep theirs.
