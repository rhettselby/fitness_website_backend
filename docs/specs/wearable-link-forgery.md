# Bug: someone can link their wearable to another user's account

**Status:** Draft · **Priority:** High (security) · **Last updated:** 2026-12-23

## Problem

An attacker can connect their own Whoop, Oura or Strava to someone else's account. Their workouts
then add to that person's score, and any wearable the person had connected from that provider is
replaced.

## Cause

When a user connects a wearable, the provider sends them back to our callback with a `state` value.
The callback uses it to decide whose account to link, but anyone can write a valid one:

| Provider | `state` today | Problem |
|---|---|---|
| Oura | `42` | Just the user ID |
| Strava | `42` | Just the user ID |
| Whoop | `<random>_42` | The random part is never checked |

User IDs are small, sequential numbers, so they are easy to guess.

## Fix

Sign the state in `wearables/views.py` with Django's built-in signing, so it can't be forged:

```python
from django.core import signing

STATE_SALT = "wearables.oauth"
STATE_MAX_AGE = 600  # seconds

def make_state(user, provider):
    return signing.dumps({"user": user.id, "provider": provider}, salt=STATE_SALT)

def read_state(state, provider):
    """The user ID in a state we issued for this provider, or None if it is invalid or expired."""
    try:
        data = signing.loads(state, salt=STATE_SALT, max_age=STATE_MAX_AGE)
    except signing.BadSignature:  # also covers expired states
        return None
    return data["user"] if data["provider"] == provider else None
```

- Use `make_state` in all three connect views, and URL-encode the result.
- Use `read_state` in all three callbacks. If it returns `None`, respond with 400 before contacting
  the provider.
- Remove Whoop's `state.split('_')`. Signed values can contain underscores.

Anyone partway through connecting during the deploy will need to start again.

## Tests

For each provider, in `wearables/tests.py`:

- A valid state links the right user.
- A plain user ID, an edited state, an expired state and another provider's state all return 400,
  change no connections and make no request to the provider.

## Not covered

An attacker could still send *their own* connect link to someone and persuade them to approve it,
which would link that person's wearable to the attacker's account. Preventing that means confirming
the logged-in user when the link is completed. It deserves its own spec.
