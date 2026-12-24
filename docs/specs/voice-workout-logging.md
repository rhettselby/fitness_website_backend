# Voice Workout Logging — Spec

**Status:** Backend built, not deployed. iOS app not started. · **Last updated:** 2026-12-23

A user says *"push day, bench press three sets of eight at 185"* and the iOS app's Add Workout form
fills itself in. They check it, fix anything wrong, and save as usual.

## Goals

- Logging a gym session by voice is faster than typing it.
- Nothing is saved until the user has reviewed it.
- Saving still goes through the existing `add/gym/`, `add/cardio/` and `add/sport/` endpoints.

**Not in v1:** the AI talking back, live transcription, several workouts in one recording, spoken
dates ("yesterday"), drinks.

## How it works

```
mic → Django → Deepgram (speech to text) → Claude (text to JSON) → form fills in → user saves
```

1. The user taps the mic in the iOS app and speaks, or types a description.
2. The app sends the audio or text to one endpoint.
3. Django gets a transcript from Deepgram (audio only), then asks Claude to turn it into workout fields.
4. The app opens the form pre-filled, with the transcript shown above it.
5. The user edits if needed and saves.

## Backend

**Endpoint:** `POST /api/fitness/parse-workout/`, JWT required. It never writes a workout.

Request (multipart form data), one of:
- `text`: up to 2,000 characters
- `audio`: a recording with an `audio/...` content type, up to 5 MB

Response:

```json
{
  "success": true,
  "transcript": "push day, bench press three sets of eight at 185",
  "workout": {
    "type": "gym",
    "activity": "Push day",
    "duration": null,
    "level": null,
    "exercises": [
      {
        "name": "Bench Press",
        "sets": [
          {"reps": 8, "weight": 185},
          {"reps": 8, "weight": 185},
          {"reps": 8, "weight": 185}
        ]
      }
    ]
  }
}
```

- `type` is `gym`, `cardio` or `sport`. For sport, `activity` holds the sport name.
- `duration` is in minutes and `weight` is in pounds, matching the current form.
- Anything the user didn't say comes back as `null`. Claude must not guess. Bodyweight exercises
  get a weight of `0`.

**Code:** `parse_workout_api` in `fitness/views.py`, and `fitness/voice.py`, which has one function per
provider so either can be swapped:
- `transcribe(audio)` calls Deepgram Nova-3 with a list of gym terms to listen for (`GYM_TERMS`).
  Don't turn on Deepgram's `smart_format`: it writes "one forty five" as "01:45", which loses the weight.
- `parse_workout(text)` calls Claude Haiku 5.5 with a JSON schema, then blanks anything the
  add-workout forms would reject.

**Errors:** `{"success": false, "error": "..."}`, with a message that can be shown to the user. Once there
is a transcript, errors include it as `transcript`, so the user never has to repeat themselves.

| Case | Status |
|---|---|
| Neither `text` nor `audio`, or not an audio file | 400 |
| Not signed in | 401 |
| Recording or text too long | 413 |
| No speech, or no workout found in the text | 422 |
| Over the daily limit (30 per user) | 429 |
| Deepgram or Claude is down, misconfigured or slow | 502 |

**Before deploying:**
- Set `DEEPGRAM_API_KEY` and `ANTHROPIC_API_KEY` on the web service on Railway. Until now only the
  Celery worker called Claude.
- `Procfile` now runs the web service with `--threads 4`. It has one worker, so without threads every
  parse would block the whole site for a few seconds.

## iOS app

- Record mono AAC (`.m4a`, sent as `audio/mp4`) and stop automatically at 60 seconds, which stays far
  below 5 MB. The server checks size, not length.
- Ask for microphone access, and fall back to the text box if it's denied.
- Leave `null` fields blank and highlight them.
- Show every set with editable reps and weight, so a misheard number is easy to spot and fix.
- On an error, put the returned `transcript` in the text box so the user can edit it and retry.
- Allow up to 60 seconds before timing out the request. Most should take a few seconds.

## Privacy

- We don't store recordings or log transcripts.
- Audio goes to Deepgram and text goes to Anthropic. Say so in the privacy policy.
- Send `mip_opt_out=true` to Deepgram to keep recordings out of its model training.

## Cost

Under one cent per log. A 15-second recording costs about $0.0014 at Deepgram, and Claude's share is
smaller. Deepgram's $200 starting credit covers well over 100,000 logs.

## Testing

- **Unit tests** (`fitness/test_voice.py`), with Deepgram and Claude mocked: each workout type, missing
  fields, every error above, and that no workout is ever saved.
- **Done 2026-12-23, against the real services:** 25 typed descriptions, and 34 recordings made with
  computer-generated voices, three times each. Every number was right. One exercise name was misheard.
  Most requests took 1 to 2 seconds.
- **Not done yet:** about 20 recordings of real people in a real gym. Check numbers most closely
  ("fifteen" vs. "fifty").

## Open questions

1. Does opting out of Deepgram's training program change the price? Their docs don't say.
2. Do any users log in kilograms? The app assumes pounds everywhere, so spoken kilos are converted.
3. Could the iOS app transcribe on the phone with Apple's Speech framework and send `text`? That would
   be free and keep audio on the device. Compare it with Deepgram on the gym recordings.
