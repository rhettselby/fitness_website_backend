"""Tests for account deletion (POST /users/api/delete-account-jwt/).

Deleting an account has to remove everything the user posted, hand any group they own to
another member, and queue the clean-up that lives outside our database: their photos on
Cloudinary and our access at their wearable providers.
"""

import json
from datetime import date
from unittest import mock

import requests
from cloudinary import CloudinaryResource
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from fitness.models import Cardio, Comment, Gym, Like
from groups.models import FitnessGroup, WeeklyScore
from insights.models import WeeklyInsight
from profile_page.models import Profile
from wearables.models import WearableConnection
from . import tasks
from .views import MAX_WRONG_PASSWORDS

URL = "/users/api/delete-account-jwt/"


def make_user(username):
    user = User.objects.create_user(username=username, password="pw")
    Profile.objects.create(user=user)
    return user


def photo(public_id):
    return CloudinaryResource(public_id, format="jpg", version=1, type="upload", resource_type="image")


# The Celery tasks are mocked in every test, so nothing reaches the broker, Cloudinary or a provider.
@mock.patch("users.views.revoke_wearable_access")
@mock.patch("users.views.delete_cloudinary_photos")
class DeleteAccountTests(TestCase):
    def setUp(self):
        cache.clear()  # wrong passwords are counted in the cache, which outlives each test
        self.alice = make_user("alice")
        self.bob = make_user("bob")

    def delete(self, user, password="pw"):
        # A TestCase never commits, so on_commit callbacks only run when captured like this.
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                URL,
                json.dumps({"password": password}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}",
            )

    def test_deletes_the_user_and_everything_they_posted(self, delete_photos, revoke):
        cardio = ContentType.objects.get_for_model(Cardio)
        alices_run = Cardio.objects.create(user=self.alice, activity="Running", image=photo("workouts/run"))
        Gym.objects.create(user=self.alice, activity="Legs")  # no photo
        bobs_run = Cardio.objects.create(user=self.bob, activity="Running")
        Comment.objects.create(user=self.alice, text="Nice", content_type=cardio, object_id=bobs_run.id)
        Like.objects.create(user=self.alice, content_type=cardio, object_id=bobs_run.id)
        # Bob's comment sits on Alice's workout, so it goes when the workout does.
        Comment.objects.create(user=self.bob, text="Fast!", content_type=cardio, object_id=alices_run.id)
        WeeklyScore.objects.create(user=self.alice, week_start=date(2026, 12, 14), score=300)
        WeeklyInsight.objects.create(
            user=self.alice, week_start=date(2026, 12, 14), headline="Big week", theme="more_active"
        )
        WearableConnection.objects.create(
            user=self.alice, device_type="strava", access_token="access", refresh_token="refresh",
            expires_at=timezone.now(),
        )
        RefreshToken.for_user(self.alice)  # saves an OutstandingToken row, as logging in does

        res = self.delete(self.alice)

        self.assertEqual(res.status_code, 200)
        self.assertFalse(User.objects.filter(username="alice").exists())
        for model in (Profile, Cardio, Gym, WeeklyScore, WeeklyInsight, WearableConnection, OutstandingToken):
            self.assertFalse(model.objects.filter(user_id=self.alice.id).exists(), model.__name__)
        self.assertFalse(OutstandingToken.objects.exists())  # not left behind with user=NULL either
        self.assertFalse(Comment.objects.exists())
        self.assertFalse(Like.objects.exists())
        # Bob is untouched.
        self.assertTrue(Cardio.objects.filter(id=bobs_run.id).exists())

        delete_photos.delay.assert_called_once_with(["workouts/run"])
        revoke.delay.assert_called_once_with("strava", "access", "refresh")

    def test_owned_group_goes_to_the_longest_standing_member(self, delete_photos, revoke):
        carol = make_user("carol")
        group = FitnessGroup.objects.create(name="Runners", owner=self.alice)
        for member in (self.alice, carol, self.bob):  # Carol joined before Bob
            group.members.add(member)

        self.assertEqual(self.delete(self.alice).status_code, 200)

        group.refresh_from_db()
        self.assertEqual(group.owner, carol)
        self.assertEqual(set(group.members.all()), {carol, self.bob})

    def test_owned_group_with_nobody_else_is_deleted(self, delete_photos, revoke):
        group = FitnessGroup.objects.create(name="Solo", owner=self.alice)
        group.members.add(self.alice)

        self.delete(self.alice)

        self.assertFalse(FitnessGroup.objects.filter(id=group.id).exists())

    def test_wrong_password_deletes_nothing(self, delete_photos, revoke):
        Cardio.objects.create(user=self.alice, activity="Running", image=photo("workouts/run"))

        res = self.delete(self.alice, password="nope")

        # 400 rather than 401: the apps treat a 401 as an expired login.
        self.assertEqual(res.status_code, 400)
        self.assertTrue(User.objects.filter(username="alice").exists())
        self.assertEqual(Cardio.objects.filter(user=self.alice).count(), 1)
        delete_photos.delay.assert_not_called()

    def test_too_many_wrong_passwords_is_a_429(self, delete_photos, revoke):
        for _ in range(MAX_WRONG_PASSWORDS):
            self.assertEqual(self.delete(self.alice, password="nope").status_code, 400)

        # Locked out now, even with the right password.
        self.assertEqual(self.delete(self.alice).status_code, 429)
        self.assertTrue(User.objects.filter(username="alice").exists())
        # Other users aren't affected.
        self.assertEqual(self.delete(self.bob).status_code, 200)

    def test_needs_a_login(self, delete_photos, revoke):
        res = self.client.post(URL, json.dumps({"password": "pw"}), content_type="application/json")

        self.assertEqual(res.status_code, 401)
        self.assertEqual(User.objects.count(), 2)

    def test_broker_being_down_does_not_fail_the_deletion(self, delete_photos, revoke):
        Cardio.objects.create(user=self.alice, activity="Running", image=photo("workouts/run"))
        delete_photos.delay.side_effect = ConnectionError("broker down")

        with self.assertLogs("users.views", level="ERROR") as logs:
            res = self.delete(self.alice)

        self.assertEqual(res.status_code, 200)
        self.assertFalse(User.objects.filter(username="alice").exists())
        self.assertIn("workouts/run", logs.output[0])  # the photo IDs are logged for manual clean-up


class TokenRefreshTests(TestCase):
    def refresh(self, token):
        return self.client.post("/api/token/refresh/", json.dumps({"refresh": str(token)}), content_type="application/json")

    def test_refresh_returns_new_tokens(self):
        res = self.refresh(RefreshToken.for_user(make_user("alice")))

        self.assertEqual(res.status_code, 200)
        self.assertIn("access", res.json())

    def test_refresh_for_a_deleted_user_is_a_401(self):
        alice = make_user("alice")
        token = RefreshToken.for_user(alice)
        alice.delete()

        # Used to be a 500. The 401 is what logs the user's other devices out.
        self.assertEqual(self.refresh(token).status_code, 401)


class CleanupTaskTests(TestCase):
    @mock.patch("users.tasks.cloudinary.uploader.destroy")
    def test_photos_are_deleted_from_cloudinary_and_its_cdn(self, destroy):
        tasks.delete_cloudinary_photos(["workouts/a", "workouts/b"])

        self.assertEqual(
            destroy.call_args_list,
            [mock.call("workouts/a", invalidate=True), mock.call("workouts/b", invalidate=True)],
        )

    @mock.patch("users.tasks.requests")
    def test_each_provider_gets_its_own_revoke_request(self, http):
        http.RequestException = requests.RequestException
        for method in (http.post, http.delete):
            method.return_value.status_code = 200

        for device_type in ("strava", "whoop", "oura", "garmin"):
            tasks.revoke_wearable_access(device_type, "access", "refresh")

        strava, oura = http.post.call_args_list
        self.assertEqual(strava.args[0], "https://www.strava.com/oauth/revoke")
        self.assertEqual(strava.kwargs["data"], {"token": "refresh"})
        self.assertEqual(oura.args[0], "https://api.ouraring.com/oauth/revoke")
        self.assertEqual(oura.kwargs["params"], {"access_token": "access"})
        whoop, garmin = http.delete.call_args_list
        self.assertEqual(whoop.args[0], "https://api.prod.whoop.com/developer/v2/user/access")
        self.assertEqual(garmin.args[0], "https://apis.garmin.com/wellness-api/rest/user/registration")
        for call in (whoop, garmin):
            self.assertEqual(call.kwargs["headers"], {"Authorization": "Bearer access"})

    @mock.patch("users.tasks.requests.delete")
    def test_a_provider_saying_no_is_logged_not_raised(self, delete):
        delete.return_value.status_code = 401  # e.g. the token had already expired

        with self.assertLogs("users.tasks", level="WARNING"):
            tasks.revoke_wearable_access("whoop", "access", "refresh")

    @mock.patch("users.tasks.requests.post")
    def test_network_trouble_is_retried_without_leaking_the_token(self, post):
        post.side_effect = requests.ConnectionError("https://api.ouraring.com/oauth/revoke?access_token=secret")

        # Called directly (no worker), retry() raises the error it would retry with.
        with self.assertRaises(RuntimeError) as ctx:
            tasks.revoke_wearable_access("oura", "secret", "refresh")

        self.assertNotIn("secret", str(ctx.exception))
