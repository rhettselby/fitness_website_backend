"""Tests for photo verification, likes, workout points and the Gym tab.

A workout photo queues ``groups.tasks.verify_workout_image``, which asks Claude whether the photo
shows the workout and, the first time it does, marks the workout verified and awards the bonus to
the workout and its owner's profile.
"""

import json
from types import SimpleNamespace
from unittest import mock

from cloudinary import CloudinaryResource
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from groups.tasks import VERIFICATION_BONUS, verify_workout_image
from profile_page.models import Profile
from .models import Booze, Cardio, Comment, Exercise, Gym, GymSet, Sport


def make_user(username, score=0):
    user = User.objects.create_user(username=username, password="pw")
    Profile.objects.create(user=user, score=score)
    return user


def claude_reply(verified=True, stop_reason="end_turn", text=None):
    if text is None:
        text = json.dumps({"verified": verified, "reasoning": "running shoes on a track"})
    return SimpleNamespace(stop_reason=stop_reason, content=[SimpleNamespace(type="text", text=text)])


class VerifyWorkoutImageTests(TestCase):
    def setUp(self):
        self.alice = make_user("alice", score=100)
        self.run = Cardio.objects.create(user=self.alice, activity="Running", score=100)
        patcher = mock.patch("groups.tasks.anthropic.Anthropic")
        self.create = patcher.start().return_value.messages.create
        self.addCleanup(patcher.stop)

    def verify(self, workout_type="cardio", workout_id=None):
        return verify_workout_image(
            "https://example.com/run.jpg", "Running", workout_type, workout_id or self.run.id, self.alice.id
        )

    def assertScores(self, workout, profile):
        self.run.refresh_from_db()
        self.assertEqual(self.run.score, workout)
        self.assertEqual(Profile.objects.get(user=self.alice).score, profile)

    def test_yes_verifies_and_awards_the_bonus(self):
        self.create.return_value = claude_reply(verified=True)

        self.assertTrue(self.verify())

        self.run.refresh_from_db()
        self.assertTrue(self.run.verified)
        self.assertScores(100 + VERIFICATION_BONUS, 100 + VERIFICATION_BONUS)
        self.assertEqual(self.create.call_args.kwargs["output_config"]["format"]["type"], "json_schema")

    def test_no_leaves_the_workout_unverified(self):
        self.create.return_value = claude_reply(verified=False)

        self.assertFalse(self.verify())

        self.run.refresh_from_db()
        self.assertFalse(self.run.verified)
        self.assertScores(100, 100)

    def test_bonus_is_awarded_once_per_workout(self):
        self.create.return_value = claude_reply(verified=True)

        self.verify()
        self.verify()  # e.g. the photo was replaced through add-image

        self.assertEqual(self.create.call_count, 1)  # the second run never reaches the API
        self.assertScores(100 + VERIFICATION_BONUS, 100 + VERIFICATION_BONUS)

    def test_racing_tasks_award_once(self):
        # Both tasks pass the "already verified?" check before either writes.
        def other_task_finishes_first(**kwargs):
            Cardio.objects.filter(id=self.run.id).update(verified=True)
            return claude_reply(verified=True)

        self.create.side_effect = other_task_finishes_first

        self.assertTrue(self.verify())
        self.assertScores(100, 100)

    def test_photo_is_sent_to_claude_over_https(self):
        # Cloudinary's image.url is http://, which the Claude API rejects with a 400.
        self.create.return_value = claude_reply(verified=True)

        verify_workout_image(
            "http://res.cloudinary.com/demo/image/upload/v1/run.jpg", "Running", "cardio", self.run.id, self.alice.id
        )

        image = self.create.call_args.kwargs["messages"][0]["content"][0]
        self.assertEqual(
            image["source"]["url"],
            "https://res.cloudinary.com/demo/image/upload/w_1024,h_1024,c_limit,q_80/v1/run.jpg",
        )

    def test_booze_and_unknown_types_skip_the_api(self):
        booze = Booze.objects.create(user=self.alice, number_of_drinks=2, drinks=["beer"])

        self.assertFalse(self.verify("booze", booze.id))
        self.assertFalse(self.verify("yoga"))
        self.create.assert_not_called()

    def test_reply_that_starts_with_markdown_still_counts(self):
        # The old startswith("yes") check read this as a "no".
        self.create.return_value = claude_reply(text='{"verified": true, "reasoning": "**Yes** - a track"}')

        self.assertTrue(self.verify())

    def test_incomplete_replies_do_not_verify(self):
        for reply in (
            claude_reply(stop_reason="refusal", text=""),
            claude_reply(stop_reason="max_tokens", text='{"verified": tr'),
            claude_reply(text="not json"),
        ):
            self.create.return_value = reply
            self.assertFalse(self.verify())
        self.assertScores(100, 100)


@mock.patch("fitness.views.verify_workout_image")
@mock.patch(
    "cloudinary.models.uploader.upload_resource",
    return_value=CloudinaryResource("workouts/abc", format="jpg", version=1, type="upload", resource_type="image"),
)
class WorkoutPhotoViewTests(TestCase):
    def setUp(self):
        self.alice = make_user("alice")
        self.bob = make_user("bob")

    def post(self, url, user, data):
        data = {**data, "image": SimpleUploadedFile("photo.jpg", b"jpg-bytes", content_type="image/jpeg")}
        return self.client.post(url, data, HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")

    def add_image(self, workout, workout_type, user):
        return self.post(f"/api/fitness/api/add-image/{workout.id}/", user, {"workout_type": workout_type})

    def test_add_image_to_sport_uses_the_sport_name(self, upload, verify):
        game = Sport.objects.create(user=self.alice, sport="Basketball")

        res = self.add_image(game, "sport", self.alice)

        self.assertEqual(res.status_code, 201)
        verify.delay.assert_called_once()
        _, exercise, workout_type, workout_id, user_id = verify.delay.call_args.args
        self.assertEqual((exercise, workout_type, workout_id, user_id), ("Basketball", "sport", game.id, self.alice.id))

    def test_add_image_to_someone_elses_workout_is_a_404(self, upload, verify):
        run = Cardio.objects.create(user=self.alice, activity="Running")

        res = self.add_image(run, "cardio", self.bob)

        self.assertEqual(res.status_code, 404)
        upload.assert_not_called()
        verify.delay.assert_not_called()
        run.refresh_from_db()
        self.assertFalse(run.image)

    def test_add_image_with_unknown_type_is_a_404(self, upload, verify):
        run = Cardio.objects.create(user=self.alice, activity="Running")

        self.assertEqual(self.add_image(run, "booze", self.alice).status_code, 404)
        verify.delay.assert_not_called()

    def test_replacing_a_photo_deletes_the_old_one_from_cloudinary(self, upload, verify):
        run = Cardio.objects.create(user=self.alice, activity="Running")

        with mock.patch("fitness.views.delete_cloudinary_photos") as delete_photos:
            self.add_image(run, "cardio", self.alice)  # the first photo replaces nothing
            delete_photos.delay.assert_not_called()

            upload.return_value = CloudinaryResource(
                "workouts/new", format="jpg", version=1, type="upload", resource_type="image"
            )
            self.assertEqual(self.add_image(run, "cardio", self.alice).status_code, 201)

        delete_photos.delay.assert_called_once_with(["workouts/abc"])

    def test_booze_photo_is_not_sent_for_verification(self, upload, verify):
        res = self.post("/api/fitness/add/booze/", self.alice, {"number_of_drinks": 2, "drinks": '["beer"]'})

        self.assertEqual(res.status_code, 201)
        self.assertIsNotNone(res.json()["booze"]["image_url"])
        verify.delay.assert_not_called()


class LikeTests(TestCase):
    def setUp(self):
        self.alice = make_user("alice")
        self.bob = make_user("bob")
        self.run = Cardio.objects.create(user=self.alice, activity="Running")

    def like(self, user, workout_type="cardio", workout_id=None):
        return self.client.post(
            "/api/fitness/api/likes/",
            json.dumps({"workout_type": workout_type, "workout_id": workout_id or self.run.id}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}",
        )

    def feed(self, user=None):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {AccessToken.for_user(user)}"} if user else {}
        workouts = self.client.get("/api/posts/recent-workouts/", **headers).json()["workouts"]
        return {(w["type"], w["id"]): w for w in workouts}

    def test_liking_twice_toggles_the_like_off(self):
        self.assertEqual(self.like(self.bob).json(), {"success": True, "liked": True, "like_count": 1})
        self.assertEqual(self.like(self.bob).json(), {"success": True, "liked": False, "like_count": 0})

    def test_each_user_counts_once(self):
        self.like(self.alice)
        self.assertEqual(self.like(self.bob).json()["like_count"], 2)

    def test_requires_login(self):
        res = self.client.post(
            "/api/fitness/api/likes/",
            json.dumps({"workout_type": "cardio", "workout_id": self.run.id}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 401)

    def test_bad_type_or_id_is_rejected(self):
        self.assertEqual(self.like(self.bob, workout_type="yoga").status_code, 400)
        self.assertEqual(self.like(self.bob, workout_id=999).status_code, 404)

    def test_feed_shows_like_count_and_whether_you_liked_it(self):
        lift = Gym.objects.create(user=self.alice, activity="Push day")
        cardio_ct = ContentType.objects.get_for_model(Cardio)
        Comment.objects.create(user=self.bob, text="nice", content_type=cardio_ct, object_id=self.run.id)
        Comment.objects.create(user=self.alice, text="thx", content_type=cardio_ct, object_id=self.run.id)
        self.like(self.alice)
        self.like(self.bob)
        self.like(self.bob, workout_type="gym", workout_id=lift.id)

        alices_feed = self.feed(self.alice)
        run, gym = alices_feed[("cardio", self.run.id)], alices_feed[("gym", lift.id)]
        # Two comments and two likes on the same run must not multiply each other's counts
        self.assertEqual((run["like_count"], run["comment_count"], run["liked"]), (2, 2, True))
        self.assertEqual((gym["like_count"], gym["liked"]), (1, False))

        logged_out_run = self.feed()[("cardio", self.run.id)]
        self.assertEqual((logged_out_run["like_count"], logged_out_run["liked"]), (2, False))


class AddWorkoutDateTests(TestCase):
    def setUp(self):
        self.alice = make_user("alice")

    def add(self, workout_type, data):
        return self.client.post(
            f"/api/fitness/add/{workout_type}/", data, HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.alice)}"
        )

    def test_each_endpoint_saves_the_date_it_is_given(self):
        date = "2026-12-20T10:00:00-08:00"
        workouts = [
            (Gym, "gym", {"activity": "Push day"}),
            (Cardio, "cardio", {"activity": "Running", "duration": 30}),
            (Sport, "sport", {"sport": "Basketball", "duration": 60, "level": "recreational"}),
        ]
        for model, workout_type, fields in workouts:
            res = self.add(workout_type, {**fields, "date": date})

            self.assertEqual(res.status_code, 201, res.content)
            self.assertEqual(model.objects.get().date.isoformat(), "2026-12-20T18:00:00+00:00")

    def test_without_a_date_the_workout_is_saved_as_now(self):
        before = timezone.now()

        res = self.add("cardio", {"activity": "Running", "duration": 30})

        self.assertEqual(res.status_code, 201)
        self.assertGreaterEqual(Cardio.objects.get().date, before)

    def test_invalid_date_is_rejected_without_saving_or_scoring(self):
        res = self.add("cardio", {"activity": "Running", "duration": 30, "date": "yesterday"})

        self.assertEqual(res.status_code, 400)
        self.assertIn("date", res.json()["errors"])
        self.assertFalse(Cardio.objects.exists())
        self.alice.profile.refresh_from_db()
        self.assertEqual(self.alice.profile.score, 0)


# Each add endpoint: its model, the fields it needs, and the points it awards.
ADD_ENDPOINTS = [
    (Gym, "gym", {"activity": "Push day"}, 150),
    (Cardio, "cardio", {"activity": "Running", "duration": 30}, 130),
    (Sport, "sport", {"sport": "Basketball", "duration": 60, "level": "recreational"}, 100),
    (Booze, "booze", {"number_of_drinks": 2, "drinks": '["beer"]'}, 24),
]


class WorkoutPointsTests(TestCase):
    """A workout and its points are saved together, and the points are added in the database."""

    def setUp(self):
        self.alice = make_user("alice", score=500)
        self.client.raise_request_exception = False  # a crash in a view is a 500, as in production

    def add(self, workout_type, fields, user=None):
        token = AccessToken.for_user(user or self.alice)
        return self.client.post(f"/api/fitness/add/{workout_type}/", fields, HTTP_AUTHORIZATION=f"Bearer {token}")

    def score(self, user=None):
        return Profile.objects.get(user=user or self.alice).score

    def test_a_normal_save_creates_one_workout_and_adds_its_points_once(self):
        total = 500
        for model, workout_type, fields, earned in ADD_ENDPOINTS:
            with self.subTest(workout_type):
                res = self.add(workout_type, fields)
                total += earned

                self.assertEqual(res.status_code, 201, res.content)
                self.assertEqual(model.objects.get().score, earned)
                self.assertEqual(self.score(), total)

    def test_when_the_workout_fails_to_save_no_points_are_added(self):
        for model, workout_type, fields, _ in ADD_ENDPOINTS:
            with self.subTest(workout_type), mock.patch.object(model, "save", side_effect=RuntimeError("upload failed")):
                self.assertEqual(self.add(workout_type, fields).status_code, 500)

                self.assertEqual(self.score(), 500)
                self.assertFalse(model.objects.exists())

    def test_when_the_points_fail_to_save_no_workout_is_kept(self):
        for model, workout_type, fields, _ in ADD_ENDPOINTS:
            with self.subTest(workout_type), mock.patch("fitness.views.add_points", side_effect=RuntimeError):
                self.assertEqual(self.add(workout_type, fields).status_code, 500)

                self.assertFalse(model.objects.exists())

    def test_a_score_change_during_the_request_is_not_overwritten(self):
        def user_loaded_before_the_weekly_reset(request):
            self.alice.profile  # loaded with 500 points
            Profile.objects.filter(user=self.alice).update(score=0)
            return self.alice

        for _, workout_type, fields, earned in ADD_ENDPOINTS:
            with self.subTest(workout_type), mock.patch(
                "fitness.views.get_user_from_token", side_effect=user_loaded_before_the_weekly_reset
            ):
                self.add(workout_type, fields)

                self.assertEqual(self.score(), earned)  # not 500 + earned

    def test_a_user_without_a_profile_gets_one_with_the_points(self):
        bob = User.objects.create_user(username="bob", password="pw")

        self.add("gym", {"activity": "Push day"}, user=bob)

        self.assertEqual(self.score(bob), 150)


def exercise(name, *sets):
    """An exercise as the apps send it: exercise("Squat", (5, 225), (5, 225))."""
    return {"name": name, "sets": [{"reps": reps, "weight": weight} for reps, weight in sets]}


class GymSetTests(TestCase):
    """Saving a gym workout's sets through add/gym, reading them back through gym-tab, and editing them."""

    def setUp(self):
        self.alice = make_user("alice")
        self.bob = make_user("bob")

    def add(self, user, exercises, **fields):
        # A string is sent as it is, to test a body that isn't the JSON the apps send.
        sent = exercises if isinstance(exercises, str) else json.dumps(exercises)
        data = {"activity": "Leg day", "exercises": sent, **fields}
        return self.client.post(
            "/api/fitness/add/gym/", data, HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}"
        )

    def edit(self, user, workout_id, body):
        # A string is sent as it is, to test a body that isn't JSON.
        sent = body if isinstance(body, str) else json.dumps(body)
        return self.client.patch(
            f"/api/fitness/api/update_gym/{workout_id}/",
            sent,
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}",
        )

    def gym_tab(self, user):
        res = self.client.get("/api/fitness/gym-tab/", HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
        self.assertEqual(res.status_code, 200)
        return res.json()

    def last_sets(self, user):
        return {e["name"]: e["last_sets"] for e in self.gym_tab(user)["exercises"]}

    def score(self, user):
        return Profile.objects.get(user=user).score

    # --- saving

    def test_saving_without_started_at_still_works_and_creates_a_row_per_set(self):
        # The web app and Add Workout send this: no started_at.
        exercises = [exercise("squat", (5, 225), (3, 242.5)), exercise("Zercher Carry", (10, 0))]

        res = self.add(self.alice, exercises)

        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()["gym"]["score"], 150)
        self.assertEqual(Gym.objects.get().exercises, exercises)  # the JSON copy is still written
        self.assertEqual(
            list(GymSet.objects.values_list("exercise__name", "exercise_order", "set_number", "reps", "weight")),
            [("Squat", 1, 1, 5, 225), ("Squat", 1, 2, 3, 242.5), ("Zercher Carry", 2, 1, 10, 0)],
        )
        # "squat" matched the built-in Squat, and the unknown name became Alice's own exercise.
        self.assertEqual(Exercise.objects.filter(name__iexact="squat").count(), 1)
        self.assertEqual(Exercise.objects.get(name="Zercher Carry").user, self.alice)

    def test_a_workout_without_exercises_still_saves(self):
        res = self.client.post(
            "/api/fitness/add/gym/",
            {"activity": "Push day"},
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.alice)}",
        )

        self.assertEqual(res.status_code, 201, res.content)
        self.assertFalse(GymSet.objects.exists())

    def test_bad_exercises_are_rejected_without_saving_or_scoring(self):
        bad = [
            "not json",
            '{"name": "Squat"}',
            [exercise("", (5, 225))],
            [exercise("x" * 76, (5, 225))],
            [exercise("Squat")],
            [exercise("Squat", (0, 225))],
            [exercise("Squat", (2.5, 225))],
            [exercise("Squat", (10000, 225))],
            [exercise("Squat", (True, 225))],
            [exercise("Squat", (5, -1))],
            [exercise("Squat", (5, 10000))],
            [exercise("Squat", (5, None))],
            [exercise("Squat", (5, 225)), "Deadlift"],
        ]
        for exercises in bad:
            with self.subTest(exercises):
                res = self.add(self.alice, exercises)

                self.assertEqual(res.status_code, 400)
                self.assertIn("error", res.json())
        self.assertFalse(Gym.objects.exists())
        self.assertEqual(self.score(self.alice), 0)

    def test_saving_twice_with_the_same_started_at_logs_one_workout(self):
        started_at = "2026-12-28T18:04:00.000Z"
        exercises = [exercise("Squat", (5, 225))]

        first = self.add(self.alice, exercises, started_at=started_at)
        retry = self.add(self.alice, exercises, started_at=started_at)

        self.assertEqual((first.status_code, retry.status_code), (201, 200))
        self.assertEqual(retry.json()["gym"]["id"], first.json()["gym"]["id"])
        self.assertEqual(Gym.objects.count(), 1)
        self.assertEqual(GymSet.objects.count(), 1)
        self.assertEqual(self.score(self.alice), 150)

        # Someone else who started at the same moment, and Alice's next workout, are new workouts.
        self.assertEqual(self.add(self.bob, exercises, started_at=started_at).status_code, 201)
        self.assertEqual(self.add(self.alice, exercises, started_at="2026-12-29T18:04:00.000Z").status_code, 201)
        self.assertEqual(self.score(self.alice), 300)

    def test_saving_30_exercises_takes_as_many_queries_as_saving_2(self):
        names = list(Exercise.objects.filter(user=None).values_list("name", flat=True)[:30])

        def queries_to_save(count):
            with CaptureQueriesContext(connection) as queries:
                res = self.add(self.alice, [exercise(name, (8, 100), (8, 100)) for name in names[:count]])
            self.assertEqual(res.status_code, 201, res.content)
            return len(queries)

        self.assertEqual(queries_to_save(30), queries_to_save(2))
        self.assertEqual(GymSet.objects.count(), 64)

    # --- reading

    def test_gym_tab_shows_last_time_and_every_recent_workout_newest_first(self):
        old_legs = self.add(
            self.alice,
            [exercise("Squat", (5, 225), (5, 225)), exercise("Leg Press", (10, 300))],
            date="2026-12-20T10:00:00Z",
        )
        new_legs = self.add(self.alice, [exercise("Squat", (5, 235), (4, 235))], date="2026-12-24T10:00:00Z")
        push = self.add(
            self.alice, [exercise("Bench Press", (8, 182.5))], activity="Push day", date="2026-12-22T10:00:00Z"
        )

        tab = self.gym_tab(self.alice)

        last_sets = {e["name"]: e["last_sets"] for e in tab["exercises"]}
        self.assertEqual(len(last_sets), Exercise.objects.filter(user=None).count())
        self.assertEqual(last_sets["Squat"], [{"reps": 5, "weight": 235}, {"reps": 4, "weight": 235}])
        self.assertEqual(last_sets["Leg Press"], [{"reps": 10, "weight": 300}])  # from the older leg day
        self.assertEqual(last_sets["Bench Press"], [{"reps": 8, "weight": 182.5}])
        self.assertEqual(last_sets["Deadlift"], [])
        self.assertEqual(
            tab["recent"],
            [
                {
                    "id": new_legs.json()["gym"]["id"],
                    "name": "Leg day",
                    "date": "2026-12-24T10:00:00+00:00",
                    "exercises": [exercise("Squat", (5, 235), (4, 235))],
                },
                {
                    "id": push.json()["gym"]["id"],
                    "name": "Push day",
                    "date": "2026-12-22T10:00:00+00:00",
                    "exercises": [exercise("Bench Press", (8, 182.5))],
                },
                # The older workout of the same name is listed too.
                {
                    "id": old_legs.json()["gym"]["id"],
                    "name": "Leg day",
                    "date": "2026-12-20T10:00:00+00:00",
                    "exercises": [exercise("Squat", (5, 225), (5, 225)), exercise("Leg Press", (10, 300))],
                },
            ],
        )

    def test_gym_tab_takes_as_many_queries_for_100_workouts_as_for_1(self):
        def add_workout(number):
            exercises = [exercise("Squat", (5, 225)), exercise(f"Custom lift {number % 9}", (8, 50), (8, 50))]
            self.add(self.alice, exercises, activity=f"Day {number % 7}")

        add_workout(0)
        with CaptureQueriesContext(connection) as queries:
            self.gym_tab(self.alice)
        self.assertEqual(len(queries), 6)  # 5, plus 1 to load the user

        for number in range(1, 100):
            add_workout(number)
        with self.assertNumQueries(6):
            tab = self.gym_tab(self.alice)
        self.assertEqual(len(tab["recent"]), 20)  # the newest 20, though only 7 names are in use

    def test_users_never_see_each_others_exercises_or_numbers(self):
        self.add(self.alice, [exercise("Squat", (5, 225)), exercise("Zercher Carry", (10, 95))])

        tab = self.gym_tab(self.bob)
        last_sets = {e["name"]: e["last_sets"] for e in tab["exercises"]}

        self.assertNotIn("Zercher Carry", last_sets)
        self.assertEqual(last_sets["Squat"], [])
        self.assertEqual(tab["recent"], [])

        # Bob typing the same name gets his own exercise, not Alice's.
        self.add(self.bob, [exercise("zercher carry", (10, 45))])
        self.assertEqual(Exercise.objects.filter(name__iexact="zercher carry").count(), 2)
        self.assertEqual(self.last_sets(self.alice)["Zercher Carry"], [{"reps": 10, "weight": 95}])

    def test_gym_tab_requires_login(self):
        self.assertEqual(self.client.get("/api/fitness/gym-tab/").status_code, 401)

    def past_gym(self, user, workout_id):
        return self.client.get(
            f"/api/fitness/api/gym/{workout_id}/", HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}"
        )

    def test_a_workout_too_old_for_history_is_found_by_its_id(self):
        squats = [exercise("Squat", (5, 225), (3, 242.5))]
        old_id = self.add(self.alice, squats, date="2025-01-05T10:00:00Z").json()["gym"]["id"]
        for _ in range(20):
            self.add(self.alice, [exercise("Bench Press", (8, 185))])
        self.assertNotIn(old_id, [recent["id"] for recent in self.gym_tab(self.alice)["recent"]])

        res = self.past_gym(self.alice, old_id)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.json()["workout"],
            {"id": old_id, "name": "Leg day", "date": "2025-01-05T10:00:00+00:00", "exercises": squats},
        )

    def test_a_workout_without_sets_is_found_with_no_exercises(self):
        gym = Gym.objects.create(user=self.alice, activity="Push day")

        res = self.past_gym(self.alice, gym.id)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["workout"]["exercises"], [])

    def test_someone_elses_workout_is_a_404_like_one_that_does_not_exist(self):
        gym_id = self.add(self.alice, [exercise("Squat", (5, 225))]).json()["gym"]["id"]

        self.assertEqual(self.past_gym(self.bob, gym_id).status_code, 404)
        self.assertEqual(self.past_gym(self.bob, gym_id).json(), self.past_gym(self.alice, gym_id + 1).json())

    def test_one_workout_requires_login_and_a_get_request(self):
        gym_id = self.add(self.alice, [exercise("Squat", (5, 225))]).json()["gym"]["id"]
        url = f"/api/fitness/api/gym/{gym_id}/"

        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.post(url).status_code, 405)

    def test_deleting_an_account_with_sets_and_custom_exercises_works(self):
        self.add(self.alice, [exercise("Squat", (5, 225)), exercise("Zercher Carry", (10, 95))])
        self.add(self.bob, [exercise("Squat", (5, 135))])

        res = self.client.post(
            "/users/api/delete-account-jwt/",
            json.dumps({"password": "pw"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.alice)}",
        )

        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(Exercise.objects.filter(name="Zercher Carry").exists())
        self.assertEqual(GymSet.objects.count(), 1)  # Bob's set, and the built-in Squat, are untouched
        self.assertEqual(self.last_sets(self.bob)["Squat"], [{"reps": 5, "weight": 135}])

    def test_deleting_a_gym_workout_deletes_its_sets_and_keeps_the_exercise_names(self):
        self.add(self.alice, [exercise("Squat", (5, 225)), exercise("Zercher Carry", (10, 95))])
        self.add(self.bob, [exercise("Squat", (5, 135))])

        Gym.objects.get(user=self.alice).delete()

        self.assertEqual(GymSet.objects.count(), 1)  # only Bob's set is left
        # The names stay in the list, so Alice can pick them for her next workout.
        self.assertTrue(Exercise.objects.filter(name="Zercher Carry", user=self.alice).exists())
        self.assertTrue(Exercise.objects.filter(name="Squat", user=None).exists())

    # --- editing

    def test_an_edit_replaces_the_sets_and_leaves_the_score_and_date_alone(self):
        started_at = "2026-12-20T09:00:00.000Z"
        added = self.add(
            self.alice, [exercise("Squat", (5, 225), (5, 225))], date="2026-12-20T10:00:00Z", started_at=started_at
        )
        gym_id = added.json()["gym"]["id"]
        edited = [exercise("Squat", (5, 235)), exercise("Zercher Carry", (10, 95))]

        res = self.edit(self.alice, gym_id, {"activity": "  Heavy legs ", "exercises": edited})

        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["gym"]["activity"], "Heavy legs")
        self.assertEqual(
            list(GymSet.objects.values_list("exercise__name", "exercise_order", "set_number", "reps", "weight")),
            [("Squat", 1, 1, 5, 235), ("Zercher Carry", 2, 1, 10, 95)],
        )
        gym = Gym.objects.get()
        self.assertEqual(gym.exercises, edited)  # the JSON copy changes with the rows
        self.assertEqual((gym.score, gym.date.isoformat()), (150, "2026-12-20T10:00:00+00:00"))
        self.assertEqual(self.score(self.alice), 150)  # an edit earns no points
        # A retry of the first save still finds this workout, so it can't be logged twice.
        self.assertEqual(self.add(self.alice, edited, started_at=started_at).json()["gym"]["id"], gym_id)
        # History and "last time" both show the edit.
        self.assertEqual(
            self.gym_tab(self.alice)["recent"],
            [{"id": gym_id, "name": "Heavy legs", "date": "2026-12-20T10:00:00+00:00", "exercises": edited}],
        )
        self.assertEqual(self.last_sets(self.alice)["Squat"], [{"reps": 5, "weight": 235}])

    def test_a_bad_edit_changes_nothing(self):
        exercises = [exercise("Squat", (5, 225))]
        gym_id = self.add(self.alice, exercises).json()["gym"]["id"]
        bad = [
            "not json",
            [exercise("Squat", (5, 235))],  # JSON, but not the object the endpoint takes
            {"exercises": exercises},
            {"activity": "   ", "exercises": exercises},
            {"activity": "x" * 76, "exercises": exercises},
            {"activity": "Heavy legs"},
            {"activity": "Heavy legs", "exercises": []},
            {"activity": "Heavy legs", "exercises": [exercise("Squat", (0, 225))]},
        ]
        for body in bad:
            with self.subTest(body):
                res = self.edit(self.alice, gym_id, body)

                self.assertEqual(res.status_code, 400)
                self.assertIn("error", res.json())
        gym = Gym.objects.get()
        self.assertEqual((gym.activity, gym.exercises), ("Leg day", exercises))
        self.assertEqual(list(GymSet.objects.values_list("reps", "weight")), [(5, 225)])

    def test_editing_someone_elses_workout_is_a_404(self):
        gym_id = self.add(self.alice, [exercise("Squat", (5, 225))]).json()["gym"]["id"]

        res = self.edit(self.bob, gym_id, {"activity": "Mine now", "exercises": [exercise("Squat", (1, 1))]})

        self.assertEqual(res.status_code, 404)
        self.assertEqual(Gym.objects.get().activity, "Leg day")
        self.assertEqual(list(GymSet.objects.values_list("reps", "weight")), [(5, 225)])

    def test_editing_requires_login_and_a_patch_request(self):
        gym_id = self.add(self.alice, [exercise("Squat", (5, 225))]).json()["gym"]["id"]
        url = f"/api/fitness/api/update_gym/{gym_id}/"

        self.assertEqual(self.client.patch(url, "{}", content_type="application/json").status_code, 401)
        self.assertEqual(self.client.post(url).status_code, 405)
