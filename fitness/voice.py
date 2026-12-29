"""Voice workout logging: turns a spoken or typed description into Add Workout fields.

- ``transcribe`` sends a recording to Deepgram and returns the text.
- ``parse_workout`` has Claude turn that text into the fields the add-workout endpoints accept.

Nothing here saves a workout. ``fitness.views.parse_workout_api`` hands the fields back to the app,
the user reviews them, and saving goes through the usual ``add/...`` endpoints.
"""

import json
import os

import anthropic
import requests

from .models import Gym, Sport

DEEPGRAM_URL = "https://api.deepgram.com/v1/listen"
PARSE_MODEL = "claude-haiku-5-5"

# Per attempt. Someone is watching a spinner, so give up well before gunicorn's 120s timeout.
TIMEOUT_SECONDS = 20

# Words Deepgram should listen for. It recommends 20-50; add to this as users report mishearings.
GYM_TERMS = [
    "AMRAP", "barbell", "bench press", "bent-over row", "Bulgarian split squat", "cable fly",
    "calf raise", "chin-up", "deadlift", "dips", "dumbbell", "face pull", "front squat",
    "goblet squat", "hack squat", "hammer curl", "hip thrust", "incline", "kettlebell",
    "lat pulldown", "lateral raise", "leg curl", "leg extension", "leg press", "lunges",
    "overhead press", "pec deck", "preacher curl", "pull-up", "push day", "RDL", "reps",
    "Romanian deadlift", "skull crusher", "superset", "tricep pushdown",
]

SYSTEM_PROMPT = """\
You fill in the Add Workout form of a fitness app. You'll get a member's description of a workout \
they did, usually transcribed from speech, so expect filler words, self-corrections and the odd \
misheard word. The member reviews the form before saving it.

Only record what they said. Use null for anything they left out, and never guess a number: a blank \
is easy to fill in, but a wrong number is easy to miss. If they correct themselves, use the correction.

type:
- gym: lifting, bodyweight or machine strength work.
- cardio: running, cycling, swimming, rowing, walking, hiking and similar.
- sport: a game or match, such as soccer, basketball or tennis.
- none: the text doesn't describe a workout they did.
If they describe more than one workout, record only the first.

activity: a short name for the workout. For gym it's what they called the session, such as "Push \
day" or "Leg day", whether or not they also list exercises. It's null if they never called it \
anything. For cardio it's the activity, such as "Running". For sport it's the sport, such as "Tennis".

duration: whole minutes. "An hour and a half" is 90.

level: only for sport, and only if they said whether it was recreational or competitive.

exercises: only for gym, otherwise an empty list.
- List every set separately: "three sets of eight at 185" is three sets of 8 reps at 185.
- Sets can differ: "185 for 8, 8 and 6" is three sets at 185 with 8, 8 and 6 reps.
- Weights are in pounds. If they said kilos, convert to the nearest whole pound.
- Weight is 0 for bodyweight exercises such as pull-ups or push-ups, unless they said they added \
weight. If a weighted exercise has no weight mentioned, weight is null.
- If they named an exercise without saying how many sets, give it one set.
- Use the exercise's usual name in title case, such as "Bench Press" or "Romanian Deadlift". If you \
don't recognize a name, keep it as written so the member can spot it.
- Keep every number exactly as they said it, even if it seems unlikely: "four sets of fifty" is 50 reps.
- Transcription can write a weight as a clock time: "three sets of five at 1:35" is 135 pounds.
"""

LEVELS = [value for value, _ in Sport.CHOICES]

# Structured output, so the reply always has the fields the form expects.
WORKOUT_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": ["gym", "cardio", "sport", "none"]},
            "activity": {"type": ["string", "null"]},
            "duration": {"type": ["integer", "null"]},
            "level": {"anyOf": [{"type": "string", "enum": LEVELS}, {"type": "null"}]},
            "exercises": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "sets": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "reps": {"type": ["integer", "null"]},
                                    "weight": {"type": ["number", "null"]},
                                },
                                "required": ["reps", "weight"],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": ["name", "sets"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["type", "activity", "duration", "level", "exercises"],
        "additionalProperties": False,
    },
}


class VoiceServiceError(Exception):
    """Deepgram or Claude is down, misconfigured, or sent back something unusable."""


def _api_key(name):
    key = os.environ.get(name)
    if not key:
        raise VoiceServiceError(f"{name} is not set")
    return key


def transcribe(audio):
    """The words spoken in ``audio``, an uploaded file. Empty if there was no speech."""
    try:
        response = requests.post(
            DEEPGRAM_URL,
            params={
                "model": "nova-3",
                # Not smart_format: it writes weights as clock times ("one forty five" -> "01:45").
                "punctuate": "true",
                "keyterm": GYM_TERMS,
                "mip_opt_out": "true",  # keep members' recordings out of Deepgram's training data
            },
            headers={
                "Authorization": f"Token {_api_key('DEEPGRAM_API_KEY')}",
                "Content-Type": audio.content_type,
            },
            data=audio.read(),
            timeout=TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()["results"]["channels"][0]["alternatives"][0]["transcript"].strip()
    except requests.RequestException as exc:
        raise VoiceServiceError(f"Deepgram request failed: {exc}") from exc
    except (KeyError, IndexError, TypeError) as exc:
        raise VoiceServiceError(f"Deepgram sent an unexpected response: {exc!r}") from exc


def parse_workout(text):
    """The workout described in ``text`` as form fields, or None if it doesn't describe one."""
    client = anthropic.Anthropic(
        api_key=_api_key("ANTHROPIC_API_KEY"), timeout=TIMEOUT_SECONDS, max_retries=1
    )
    try:
        response = client.messages.create(
            model=PARSE_MODEL,
            max_tokens=8000,
            output_config={"effort": "medium", "format": WORKOUT_FORMAT},
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": text}],
        )
    except anthropic.APIError as exc:
        raise VoiceServiceError(f"Claude request failed: {type(exc).__name__}: {exc}") from exc

    # A refusal or a max_tokens cut-off has no complete workout to read.
    if response.stop_reason != "end_turn":
        raise VoiceServiceError(f"Claude stopped with stop_reason={response.stop_reason}")
    reply = next((block.text for block in response.content if block.type == "text"), "")
    try:
        return _clean(json.loads(reply))
    except json.JSONDecodeError as exc:
        raise VoiceServiceError("Claude's reply wasn't valid JSON") from exc


def _clean(workout):
    """Holds Claude's reply to what the add-workout forms accept, blanking what they'd reject.

    The schema guarantees the fields and their types, but not lengths, ranges or the
    capitalization of enum values.
    """
    workout_type = workout["type"].lower()
    if workout_type == "none":
        return None
    is_gym, is_sport = workout_type == "gym", workout_type == "sport"

    activity = (workout["activity"] or "").strip()[:Gym._meta.get_field("activity").max_length]
    exercises = [
        {
            "name": exercise["name"].strip(),
            "sets": [
                {"reps": _at_least(1, s["reps"]), "weight": _at_least(0, s["weight"])}
                for s in exercise["sets"]
            ],
        }
        for exercise in workout["exercises"]
        # The exercise list reads the first set, so one without any would break it.
        if exercise["name"].strip() and exercise["sets"]
    ]
    return {
        "type": workout_type,
        "activity": activity or None,
        "duration": None if is_gym else _at_least(1, workout["duration"]),
        "level": workout["level"].lower() if is_sport and workout["level"] else None,
        "exercises": exercises if is_gym else [],
    }


def _at_least(minimum, number):
    return number if number is not None and number >= minimum else None
