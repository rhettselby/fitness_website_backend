"""Tests for voice workout logging.

``POST /api/fitness/parse-workout/`` takes a recording or a typed description, has Deepgram
transcribe the recording and Claude pull out the workout, and returns the add-workout fields for
the user to review. It never saves anything.
"""

import json
from types import SimpleNamespace
from unittest import mock

import anthropic
import httpx
import requests
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework_simplejwt.tokens import AccessToken

from . import views
from .models import Cardio, Gym, Sport

URL = "/api/fitness/parse-workout/"


def workout(**fields):
    """A workout as Claude would return it."""
    return {"type": "gym", "activity": None, "duration": None, "level": None, "exercises": [], **fields}


def claude_reply(reply, stop_reason="end_turn"):
    # Haiku 5.5 thinks by default, so a real reply can lead with a thinking block before the text.
    return SimpleNamespace(stop_reason=stop_reason, content=[
        SimpleNamespace(type="thinking", thinking=""),
        SimpleNamespace(type="text", text=reply if isinstance(reply, str) else json.dumps(reply)),
    ])


def deepgram_reply(transcript="", status=200, body=None):
    response = requests.Response()
    response.status_code = status
    if body is None:
        body = {"results": {"channels": [{"alternatives": [{"transcript": transcript}]}]}}
    response._content = json.dumps(body).encode()
    return response


def recording(size=100, content_type="audio/mp4"):
    return SimpleUploadedFile("workout.m4a", b"x" * size, content_type=content_type)


class ParseWorkoutTests(TestCase):
    def setUp(self):
        cache.clear()  # the daily limit is counted in the cache, which outlives each test
        self.alice = User.objects.create_user(username="alice", password="pw")
        for patcher in (
            mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test", "DEEPGRAM_API_KEY": "test"}),
            mock.patch("builtins.print"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        claude = mock.patch("fitness.voice.anthropic.Anthropic")
        self.claude = claude.start().return_value.messages.create
        self.addCleanup(claude.stop)
        deepgram = mock.patch("fitness.voice.requests.post")
        self.deepgram = deepgram.start()
        self.addCleanup(deepgram.stop)

    def post(self, user=None, **data):
        token = AccessToken.for_user(user or self.alice)
        return self.client.post(URL, data, HTTP_AUTHORIZATION=f"Bearer {token}")

    def parsed(self, reply):
        """The workout the app gets when Claude returns ``reply``."""
        self.claude.return_value = claude_reply(reply)
        res = self.post(text="a workout")
        self.assertEqual(res.status_code, 200)
        return res.json()["workout"]

    # What comes back

    def test_text_becomes_a_gym_workout(self):
        sets = [{"reps": 8, "weight": 185}] * 3
        reply = workout(activity="Push day", exercises=[{"name": "Bench Press", "sets": sets}])
        self.claude.return_value = claude_reply(reply)

        res = self.post(text="  push day, bench three sets of eight at 185 ")

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {
            "success": True,
            "transcript": "push day, bench three sets of eight at 185",
            "workout": reply,
        })
        self.deepgram.assert_not_called()
        request = self.claude.call_args.kwargs
        self.assertEqual(request["messages"][0]["content"], "push day, bench three sets of eight at 185")
        self.assertEqual(request["output_config"]["format"]["type"], "json_schema")

    def test_recording_is_transcribed_first(self):
        self.deepgram.return_value = deepgram_reply("ran for forty minutes")
        self.claude.return_value = claude_reply(workout(type="cardio", activity="Running", duration=40))

        res = self.post(audio=recording())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["transcript"], "ran for forty minutes")
        self.assertEqual(res.json()["workout"]["duration"], 40)
        self.assertEqual(self.claude.call_args.kwargs["messages"][0]["content"], "ran for forty minutes")
        request = self.deepgram.call_args.kwargs
        self.assertEqual(request["data"], b"x" * 100)
        self.assertEqual(request["headers"]["Content-Type"], "audio/mp4")
        self.assertEqual(request["params"]["model"], "nova-3")
        self.assertEqual(request["params"]["mip_opt_out"], "true")
        self.assertNotIn("smart_format", request["params"])  # it turns "one forty five" into "01:45"

    def test_sport_keeps_its_level(self):
        self.assertEqual(
            self.parsed(workout(type="sport", activity="Tennis", duration=90, level="competitive")),
            workout(type="sport", activity="Tennis", duration=90, level="competitive"),
        )

    def test_nothing_is_saved(self):
        self.parsed(workout(activity="Push day"))
        self.parsed(workout(type="cardio", activity="Running", duration=40))
        self.parsed(workout(type="sport", activity="Tennis", duration=90))

        self.assertFalse(Gym.objects.exists() or Cardio.objects.exists() or Sport.objects.exists())

    # Holding Claude's reply to what the forms accept

    def test_missing_details_stay_blank(self):
        exercises = [{"name": "Squat", "sets": [{"reps": None, "weight": None}]}]
        self.assertEqual(self.parsed(workout(exercises=exercises)), workout(exercises=exercises))

    def test_impossible_numbers_are_blanked(self):
        result = self.parsed(workout(exercises=[
            {"name": "Pull-up", "sets": [{"reps": 0, "weight": -5}, {"reps": 10, "weight": 0}]},
        ]))
        self.assertEqual(
            result["exercises"][0]["sets"], [{"reps": None, "weight": None}, {"reps": 10, "weight": 0}]
        )
        self.assertIsNone(self.parsed(workout(type="cardio", activity="Running", duration=0))["duration"])

    def test_fields_from_another_workout_type_are_dropped(self):
        extras = {"duration": 40, "level": "competitive",
                  "exercises": [{"name": "Squat", "sets": [{"reps": 5, "weight": 225}]}]}
        gym = self.parsed(workout(type="gym", **extras))
        cardio = self.parsed(workout(type="cardio", **extras))

        self.assertEqual((gym["duration"], gym["level"], len(gym["exercises"])), (None, None, 1))
        self.assertEqual((cardio["duration"], cardio["level"], cardio["exercises"]), (40, None, []))

    def test_tidies_names_and_capitalization(self):
        result = self.parsed(workout(type="Sport", activity=" " + "x" * 100, level="Competitive"))

        self.assertEqual((result["type"], result["level"]), ("sport", "competitive"))
        self.assertEqual(result["activity"], "x" * 75)  # the column's max_length

    def test_exercises_without_a_name_or_sets_are_dropped(self):
        one_set = [{"reps": 5, "weight": 225}]
        result = self.parsed(workout(exercises=[
            {"name": "Squat", "sets": []}, {"name": " ", "sets": one_set}, {"name": "Deadlift", "sets": one_set},
        ]))
        self.assertEqual([e["name"] for e in result["exercises"]], ["Deadlift"])

    # Requests that are turned away

    def test_requires_login_and_post(self):
        self.assertEqual(self.client.post(URL, {"text": "ran"}).status_code, 401)
        self.assertEqual(self.client.get(URL).status_code, 405)

    def test_needs_text_or_audio(self):
        self.assertEqual(self.post().status_code, 400)
        self.assertEqual(self.post(text="   ").status_code, 400)
        self.assertEqual(self.post(audio=recording(content_type="image/png")).status_code, 400)
        self.claude.assert_not_called()
        self.deepgram.assert_not_called()

    def test_too_long(self):
        self.assertEqual(self.post(text="x" * (views.MAX_WORKOUT_TEXT_LENGTH + 1)).status_code, 413)
        with mock.patch.object(views, "MAX_RECORDING_BYTES", 10):
            self.assertEqual(self.post(audio=recording(size=11)).status_code, 413)
        self.deepgram.assert_not_called()

        self.deepgram.return_value = deepgram_reply("x" * (views.MAX_WORKOUT_TEXT_LENGTH + 1))
        self.assertEqual(self.post(audio=recording()).status_code, 413)
        self.claude.assert_not_called()

    def test_daily_limit_is_per_user(self):
        self.claude.return_value = claude_reply(workout(activity="Push day"))
        bob = User.objects.create_user(username="bob", password="pw")
        with mock.patch.object(views, "MAX_PARSES_PER_DAY", 2):
            statuses = [self.post(text="push day").status_code for _ in range(3)]
            self.assertEqual(statuses, [200, 200, 429])
            self.assertEqual(self.post(user=bob, text="push day").status_code, 200)
        self.assertEqual(self.claude.call_count, 3)

    def test_no_speech(self):
        self.deepgram.return_value = deepgram_reply("")

        self.assertEqual(self.post(audio=recording()).status_code, 422)
        self.claude.assert_not_called()

    def test_no_workout_in_the_text(self):
        self.claude.return_value = claude_reply(workout(type="none"))

        res = self.post(text="what's the weather")

        self.assertEqual(res.status_code, 422)
        self.assertEqual(res.json()["transcript"], "what's the weather")

    # Provider trouble is always a 502, and never loses the user's words

    def test_deepgram_trouble(self):
        for outcome in (
            requests.Timeout("timed out"),
            deepgram_reply(status=401),
            deepgram_reply(status=500),
            deepgram_reply(body={"results": {"channels": []}}),
        ):
            with self.subTest(outcome=outcome):
                self.deepgram.side_effect = [outcome]
                self.assertEqual(self.post(audio=recording()).status_code, 502)
        self.claude.assert_not_called()

    def test_claude_trouble_keeps_the_transcript(self):
        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        for outcome in (
            anthropic.APITimeoutError(request=request),
            anthropic.AuthenticationError("bad key", response=httpx.Response(401, request=request), body=None),
            anthropic.InternalServerError("down", response=httpx.Response(500, request=request), body=None),
            claude_reply("", stop_reason="refusal"),
            claude_reply('{"type": "gy', stop_reason="max_tokens"),
            claude_reply("not json"),
        ):
            with self.subTest(outcome=outcome):
                self.deepgram.return_value = deepgram_reply("ran for forty minutes")
                self.claude.side_effect = [outcome]
                res = self.post(audio=recording())
                self.assertEqual(res.status_code, 502)
                self.assertEqual(res.json()["transcript"], "ran for forty minutes")

    def test_missing_api_keys(self):
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "", "DEEPGRAM_API_KEY": ""}):
            self.assertEqual(self.post(text="ran").status_code, 502)
            self.assertEqual(self.post(audio=recording()).status_code, 502)
        self.claude.assert_not_called()
        self.deepgram.assert_not_called()
