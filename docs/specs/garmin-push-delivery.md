# Bug: Garmin workouts never arrive, and "Sync" returns a 400

**Status:** Draft · **Priority:** High · **Last updated:** 2026-12-26

## Problem

- A connected Garmin user's workouts are dropped, with no error shown. Garmin may not resend them.
- Tapping Sync on the Garmin card always fails with a 400.

## Cause

Our Garmin developer account is on the Starter tier. The code was written for what Enterprise allows:

| | Code expects | Starter provides |
|---|---|---|
| New workouts | A "ping": a link to fetch the workout from | A "push": the workout itself |
| Past workouts | Can be requested (backfill) | Not included |

- `garmin_webhook` ignores any activity without a `callbackURL`, which is every push. It still
  answers 200, so Garmin counts the workout as delivered.
- `sync_garmin` only requests a backfill. Garmin refuses, and we return that as a 400.

## Fix

### 1. Accept pushed workouts (`wearables/views.py`, `wearables/tasks.py`)

- `garmin_webhook`: group the `activities` by `userId`, and queue each linked user's activities for
  the worker. Still log and skip users who aren't linked.
- `sync_garmin_for_user(user, callback_url)` becomes `save_garmin_activities(user, activities)`.
  Remove the URL check and the fetch. Keep the filters, the scoring and the `last_sync` update.
- `sync_garmin_ping` becomes `save_garmin_push(user_id, activities)`, with the same retries.
- Answer 200 only once everything is queued. If queueing fails, let it return a 500 so Garmin can
  resend. `add_workout` already ignores repeats.

### 2. Protect the webhook

A ping was safe to trust because we fetched the workout from Garmin ourselves. A push is not: anyone
who knows a Garmin user ID could post fake workouts for points.

- Change the route to `garmin/webhook/<str:token>/` and remove the old one.
- Before reading the body, compare the token with a new `GARMIN_WEBHOOK_TOKEN` environment variable
  using `constant_time_compare`. Return 403 if it is wrong.
- If the variable isn't set, log an error and reject every request.

### 3. Remove Garmin sync

- **Backend:** delete `sync_garmin`, its route, `request_garmin_backfill`, and the backfill call in
  `garmin_callback`.
- **Web:** in `WearablesSettings`, delete `syncGarmin`, make `onSync` optional, and hide the button
  when it is missing. On the Garmin card show "New workouts appear automatically". Edit both the
  `.tsx` and `.js` files, because the `.js` one is what runs.
- **Mobile:** no change. The app doesn't list Garmin yet.

Keep `fresh_garmin_connection` and the periodic token refresh. Disconnecting still needs them.

## Rollout

1. Set `GARMIN_WEBHOOK_TOKEN` to a long random value on the Railway web service.
2. Deploy the backend.
3. In Garmin's developer portal, set Activities to push. Point Activities, Deregistrations and User
   Permissions at the new URL.
4. Record a Garmin run of at least 10 minutes (shorter ones are skipped) and check that it appears
   once, with points.
5. Deploy the web app.

The push format comes from third-party sources. Before step 2, check it against the Activity API
document in the developer portal, along with whether Garmin resends after a 500.

## Tests

In `wearables/tests.py`, replace the ping, fetch and backfill tests with:

- A pushed run is saved and scored once, even if it is pushed twice.
- One push covering two linked users and a stranger saves only the linked users' workouts.
- Short, old and multisport-leg activities are still skipped.
- A missing or wrong token, or an unset variable, saves nothing and removes no connections.
- A queueing failure does not return 200.
- Connecting Garmin makes no backfill request.

## Not covered

- Workouts from before this is live can't be imported on Starter.
- Workouts that reach Garmin more than 3 days after they were recorded are still skipped, so that
  importing old history doesn't score points.
