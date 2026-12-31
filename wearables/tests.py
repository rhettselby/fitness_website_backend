"""Tests for the wearable sync token-refresh path.

Background (Aug 2026): Whoop's token endpoint returned transient 502s around hourly
boundaries; the old refresh code deactivated a connection on ANY non-200, so every Whoop
user was silently disconnected. Oura had the mirror problem (never deactivating, retrying a
dead token forever). These tests pin down the intended behaviour of the shared
``ensure_fresh_token`` helper and the sync functions that use it.
"""

import base64
import hashlib
import json
import time
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import requests
from django.contrib.auth.models import User
from django.core import mail, signing
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from fitness.models import Cardio, Sport
from notifications.tasks import send_wearable_reconnect_email
from profile_page.models import Profile
from . import tasks, views
from .models import WearableConnection
from .views import (CONFIG_ERROR, REFRESH_FAILURE_LIMIT, TOKEN_REJECTED, TRANSIENT,
                    TokenRefreshError, add_workout, classify_refresh_failure, ensure_fresh_token,
                    sync_oura_for_user, sync_strava_for_user, sync_whoop_for_user)


class FakeResponse:
    """Minimal stand-in for requests.Response."""

    def __init__(self, status_code, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        if text is not None:
            self.text = text
        else:
            self.text = json.dumps(payload) if payload is not None else ''

    def json(self):
        if self._payload is None:
            raise ValueError("no JSON body")
        return self._payload


def iso(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')


def whoop_payload(now=None, workout_id='w-1', sport_name='Running', minutes=45, strain=12.0):
    now = now or timezone.now()
    return {"records": [{
        "id": workout_id, "user_id": 22452524, "sport_id": 0, "sport_name": sport_name,
        "start": iso(now - timedelta(hours=3)), "end": iso(now - timedelta(hours=3) + timedelta(minutes=minutes)),
        "score_state": "SCORED", "score": {"strain": strain},
    }], "next_token": None}


REFRESH_OK = {"access_token": "A2", "refresh_token": "R2", "expires_in": 3600, "scope": "offline read:workout"}
INVALID_GRANT = {"error": "invalid_grant", "error_description": "The provided authorization grant is invalid"}
INVALID_CLIENT = {"error": "invalid_client", "error_description": "Client authentication failed"}


class WearableTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='whooper', password='pw', email='whooper@example.com')
        Profile.objects.create(user=self.user)
        # sync functions read the client id/secret from module globals populated from env
        for name in ('WHOOP_CLIENT_ID', 'WHOOP_CLIENT_SECRET', 'OURA_CLIENT_ID', 'OURA_CLIENT_SECRET',
                     'STRAVA_CLIENT_ID', 'STRAVA_CLIENT_SECRET', 'GARMIN_CLIENT_ID', 'GARMIN_CLIENT_SECRET',
                     'GARMIN_WEBHOOK_TOKEN'):
            p = mock.patch.object(views, name, f'test-{name.lower()}')
            p.start()
            self.addCleanup(p.stop)
        # Run the reconnect email inline instead of via the Celery broker.
        p = mock.patch.object(views, '_notify_reconnect_needed',
                              side_effect=lambda conn: send_wearable_reconnect_email(conn.user_id, conn.device_type))
        self.notify_mock = p.start()
        self.addCleanup(p.stop)

    def make_connection(self, device_type='whoop', expired=True, **overrides):
        now = timezone.now()
        fields = dict(
            user=self.user, device_type=device_type, is_active=True,
            access_token='A1', refresh_token='R1',
            expires_at=(now - timedelta(minutes=5)) if expired else (now + timedelta(hours=1)),
            external_user_id='22452524',
        )
        fields.update(overrides)
        return WearableConnection.objects.create(**fields)

    def patch_http(self, post=None, get=None):
        """Patch requests.post/get as used by wearables.views; returns (post_mock, get_mock)."""
        post_mock = mock.patch.object(views.requests, 'post', **(post or {})).start()
        get_mock = mock.patch.object(views.requests, 'get', **(get or {})).start()
        self.addCleanup(mock.patch.stopall)
        return post_mock, get_mock


class ClassifyRefreshFailureTests(TestCase):
    def test_gateway_and_rate_limit_errors_are_transient(self):
        self.assertEqual(classify_refresh_failure(FakeResponse(502, text='<html>502 Bad Gateway</html>')), TRANSIENT)
        self.assertEqual(classify_refresh_failure(FakeResponse(504, text='<html>504</html>')), TRANSIENT)
        self.assertEqual(classify_refresh_failure(FakeResponse(429, {"error": "rate_limited"})), TRANSIENT)

    def test_non_json_4xx_from_a_proxy_is_transient(self):
        self.assertEqual(classify_refresh_failure(FakeResponse(403, text='<html>Attention Required! | Cloudflare</html>')), TRANSIENT)

    def test_oauth_grant_errors_are_token_rejections(self):
        self.assertEqual(classify_refresh_failure(FakeResponse(400, INVALID_GRANT)), TOKEN_REJECTED)
        # ORY Hydra (Whoop) answers a used/rotated refresh token with invalid_request
        self.assertEqual(classify_refresh_failure(FakeResponse(400, {"error": "invalid_request", "error_hint": "..."})), TOKEN_REJECTED)
        self.assertEqual(classify_refresh_failure(FakeResponse(401, {"error": "token_inactive"})), TOKEN_REJECTED)
        # Strava's shape for a bad refresh token
        self.assertEqual(classify_refresh_failure(FakeResponse(400, {
            "message": "Bad Request",
            "errors": [{"resource": "RefreshToken", "field": "refresh_token", "code": "invalid"}]})), TOKEN_REJECTED)

    def test_our_credentials_being_rejected_is_a_config_error(self):
        self.assertEqual(classify_refresh_failure(FakeResponse(401, INVALID_CLIENT)), CONFIG_ERROR)
        self.assertEqual(classify_refresh_failure(FakeResponse(400, {"error": "invalid_scope"})), CONFIG_ERROR)
        self.assertEqual(classify_refresh_failure(FakeResponse(401, {
            "message": "Authorization Error",
            "errors": [{"resource": "Application", "field": "client_id", "code": "invalid"}]})), CONFIG_ERROR)


class WhoopRefreshTests(WearableTestCase):
    def test_valid_token_is_used_without_refreshing(self):
        conn = self.make_connection(expired=False)
        post, get = self.patch_http(get={'return_value': FakeResponse(200, whoop_payload())})

        result = sync_whoop_for_user(self.user, days_back=1)

        self.assertEqual(result, {"success": True, "workouts_added": 1})
        post.assert_not_called()
        self.assertEqual(get.call_args.kwargs['headers'], {'Authorization': 'Bearer A1'})
        self.assertIn('timeout', get.call_args.kwargs)
        conn.refresh_from_db()
        self.assertIsNotNone(conn.last_sync)

    def test_expired_token_is_refreshed_with_scope_offline_and_rotated(self):
        conn = self.make_connection(expired=True, refresh_failures=2)
        post, get = self.patch_http(post={'return_value': FakeResponse(200, REFRESH_OK)},
                                    get={'return_value': FakeResponse(200, whoop_payload())})

        result = sync_whoop_for_user(self.user, days_back=1)

        self.assertEqual(result["workouts_added"], 1)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], 'https://api.prod.whoop.com/oauth/oauth2/token')
        self.assertEqual(post.call_args.kwargs['data'], {
            'grant_type': 'refresh_token', 'refresh_token': 'R1',
            'client_id': 'test-whoop_client_id', 'client_secret': 'test-whoop_client_secret',
            'scope': 'offline',
        })
        self.assertIn('timeout', post.call_args.kwargs)
        # the data call used the NEW access token
        self.assertEqual(get.call_args.kwargs['headers'], {'Authorization': 'Bearer A2'})
        conn.refresh_from_db()
        self.assertEqual((conn.access_token, conn.refresh_token), ('A2', 'R2'))
        self.assertGreater(conn.expires_at, timezone.now() + timedelta(minutes=55))
        self.assertEqual(conn.refresh_failures, 0, "a successful refresh resets the strike counter")
        self.assertTrue(conn.is_active)

    def test_token_about_to_expire_is_refreshed_early(self):
        self.make_connection(expires_at=timezone.now() + timedelta(seconds=60))
        post, _ = self.patch_http(post={'return_value': FakeResponse(200, REFRESH_OK)},
                                  get={'return_value': FakeResponse(200, {"records": []})})
        sync_whoop_for_user(self.user, days_back=1)
        post.assert_called_once()

    def test_transient_502_from_token_endpoint_does_not_deactivate(self):
        conn = self.make_connection(expired=True)
        post, get = self.patch_http(post={'return_value': FakeResponse(502, text='<html>502 Bad Gateway</html>')})

        with self.assertRaises(TokenRefreshError) as ctx:
            sync_whoop_for_user(self.user, days_back=1)

        self.assertFalse(ctx.exception.deactivated)
        get.assert_not_called()
        conn.refresh_from_db()
        self.assertTrue(conn.is_active, "a 502 must NOT switch the connection off")
        self.assertEqual(conn.refresh_failures, 0, "transient failures don't count as strikes")
        self.assertEqual((conn.access_token, conn.refresh_token), ('A1', 'R1'))
        self.assertEqual(len(mail.outbox), 0)
        self.notify_mock.assert_not_called()

    def test_timeout_and_connection_errors_do_not_deactivate(self):
        conn = self.make_connection(expired=True)
        for exc in (requests.Timeout("read timed out"), requests.ConnectionError("reset")):
            with self.subTest(exc=type(exc).__name__):
                self.patch_http(post={'side_effect': exc})
                with self.assertRaises(TokenRefreshError) as ctx:
                    sync_whoop_for_user(self.user, days_back=1)
                self.assertFalse(ctx.exception.deactivated)
                conn.refresh_from_db()
                self.assertTrue(conn.is_active)
                self.assertEqual(conn.refresh_failures, 0)

    def test_repeated_definitive_rejections_deactivate_and_email_the_user(self):
        conn = self.make_connection(expired=True)
        post, get = self.patch_http(post={'return_value': FakeResponse(400, INVALID_GRANT)})

        for strike in range(1, REFRESH_FAILURE_LIMIT):
            with self.assertRaises(TokenRefreshError) as ctx:
                sync_whoop_for_user(self.user, days_back=1)
            self.assertFalse(ctx.exception.deactivated)
            conn.refresh_from_db()
            self.assertTrue(conn.is_active, f"still active after strike {strike}")
            self.assertEqual(conn.refresh_failures, strike)
            self.assertEqual(len(mail.outbox), 0)

        with self.assertRaises(TokenRefreshError) as ctx:
            sync_whoop_for_user(self.user, days_back=1)
        self.assertTrue(ctx.exception.deactivated)
        conn.refresh_from_db()
        self.assertFalse(conn.is_active)
        self.assertEqual(conn.refresh_failures, REFRESH_FAILURE_LIMIT)
        self.assertEqual(post.call_count, REFRESH_FAILURE_LIMIT)
        get.assert_not_called()

        # user was told to re-link
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ['whooper@example.com'])
        self.assertIn('Whoop', msg.subject)
        self.assertIn('/connect', msg.body)

        # and the deactivated connection is no longer synced
        with self.assertRaisesMessage(Exception, "Whoop not connected"):
            sync_whoop_for_user(self.user, days_back=1)

    def test_provider_rejecting_our_client_credentials_never_deactivates(self):
        conn = self.make_connection(expired=True)
        self.patch_http(post={'return_value': FakeResponse(401, INVALID_CLIENT)})

        with self.assertRaises(TokenRefreshError) as ctx:
            sync_whoop_for_user(self.user, days_back=1)

        self.assertFalse(ctx.exception.deactivated)
        conn.refresh_from_db()
        self.assertTrue(conn.is_active)
        self.assertEqual(conn.refresh_failures, 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_missing_client_credentials_fail_before_calling_the_provider(self):
        conn = self.make_connection(expired=True)
        post, _ = self.patch_http()
        with mock.patch.object(views, 'WHOOP_CLIENT_SECRET', None):
            with self.assertRaises(TokenRefreshError):
                sync_whoop_for_user(self.user, days_back=1)
        post.assert_not_called()
        conn.refresh_from_db()
        self.assertTrue(conn.is_active)

    def test_uses_tokens_stored_by_a_concurrent_sync_instead_of_refreshing_again(self):
        # Our in-memory instance is stale (expired), but another process already refreshed
        # the row. We must reuse its tokens rather than burn the (rotated) refresh token.
        conn = self.make_connection(expired=True)
        stale = WearableConnection.objects.get(pk=conn.pk)
        WearableConnection.objects.filter(pk=conn.pk).update(
            access_token='A9', refresh_token='R9', expires_at=timezone.now() + timedelta(hours=1))
        post, _ = self.patch_http()

        fresh = ensure_fresh_token(stale, token_url='https://example/token', client_id='c',
                                   client_secret='s', provider_label='Whoop')

        post.assert_not_called()
        self.assertEqual((fresh.access_token, fresh.refresh_token), ('A9', 'R9'))

    def test_last_sync_save_does_not_clobber_tokens_written_by_another_process(self):
        conn = self.make_connection(expired=False)

        def get_and_rotate_elsewhere(url, **kwargs):
            # simulate the worker refreshing the row while this (webhook) sync is mid-flight
            WearableConnection.objects.filter(pk=conn.pk).update(access_token='A-worker', refresh_token='R-worker')
            return FakeResponse(200, {"records": []})

        self.patch_http(get={'side_effect': get_and_rotate_elsewhere})
        sync_whoop_for_user(self.user, days_back=1)

        conn.refresh_from_db()
        self.assertEqual((conn.access_token, conn.refresh_token), ('A-worker', 'R-worker'),
                         "the trailing save must only write last_sync, not stale token columns")
        self.assertIsNotNone(conn.last_sync)

    def test_401_from_data_api_forces_refresh_on_next_sync(self):
        conn = self.make_connection(expired=False)
        post, get = self.patch_http(post={'return_value': FakeResponse(200, REFRESH_OK)},
                                    get={'side_effect': [FakeResponse(401, {"error": "unauthorized"}),
                                                         FakeResponse(200, {"records": []})]})

        with self.assertRaisesMessage(Exception, "401"):
            sync_whoop_for_user(self.user, days_back=1)
        post.assert_not_called()
        conn.refresh_from_db()
        self.assertLessEqual(conn.expires_at, timezone.now())
        self.assertTrue(conn.is_active)

        sync_whoop_for_user(self.user, days_back=1)     # next tick: refresh happens
        post.assert_called_once()

    # Captured at import time, i.e. before setUp() patches the module attribute.
    _real_notify = staticmethod(views._notify_reconnect_needed)

    def test_notify_helper_queues_the_celery_task(self):
        conn = self.make_connection()
        with mock.patch.object(send_wearable_reconnect_email, 'delay') as delay:
            self._real_notify(conn)
            delay.assert_called_once_with(conn.user_id, 'whoop')

    def test_notify_helper_swallows_broker_errors(self):
        # A dead Redis must not turn "connection deactivated" into an unhandled crash.
        conn = self.make_connection()
        with mock.patch.object(send_wearable_reconnect_email, 'delay', side_effect=OSError("broker down")):
            self._real_notify(conn)  # must not raise


class OuraAndStravaSharedRefreshTests(WearableTestCase):
    def test_oura_transient_504_does_not_deactivate(self):
        conn = self.make_connection(device_type='oura', expired=True)
        self.patch_http(post={'return_value': FakeResponse(504, text='<!DOCTYPE HTML ...>504 Gateway Timeout')})
        with self.assertRaises(TokenRefreshError):
            sync_oura_for_user(self.user, days_back=1)
        conn.refresh_from_db()
        self.assertTrue(conn.is_active)
        self.assertEqual(conn.refresh_failures, 0)

    def test_oura_dead_refresh_token_is_eventually_deactivated_instead_of_retrying_forever(self):
        conn = self.make_connection(device_type='oura', expired=True)
        post, _ = self.patch_http(post={'return_value': FakeResponse(
            400, {"status": 400, "error": "invalid_request", "error_description": "Invalid request"})})
        for _ in range(REFRESH_FAILURE_LIMIT):
            with self.assertRaises(TokenRefreshError):
                sync_oura_for_user(self.user, days_back=1)
        conn.refresh_from_db()
        self.assertFalse(conn.is_active)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Oura', mail.outbox[0].subject)
        self.assertEqual(post.call_args.args[0], 'https://api.ouraring.com/oauth/token')
        self.assertNotIn('scope', post.call_args.kwargs['data'])

    def test_strava_refresh_success_and_transient_failure(self):
        conn = self.make_connection(device_type='strava', expired=True)
        post, get = self.patch_http(post={'return_value': FakeResponse(200, {
            "access_token": "SA2", "refresh_token": "SR2", "expires_in": 21600})},
            get={'return_value': FakeResponse(200, [])})
        sync_strava_for_user(self.user, days_back=1)
        self.assertEqual(post.call_args.args[0], 'https://www.strava.com/oauth/token')
        conn.refresh_from_db()
        self.assertEqual((conn.access_token, conn.refresh_token), ('SA2', 'SR2'))

        WearableConnection.objects.filter(pk=conn.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.patch_http(post={'return_value': FakeResponse(503, text='Service Unavailable')})
        with self.assertRaises(TokenRefreshError):
            sync_strava_for_user(self.user, days_back=1)
        conn.refresh_from_db()
        self.assertTrue(conn.is_active)


class ReconnectEmailTaskTests(WearableTestCase):
    def test_sends_reconnect_email(self):
        send_wearable_reconnect_email(self.user.id, 'whoop')
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.subject, "Your Whoop connection needs to be re-linked")
        self.assertIn("Whoop", msg.body)
        self.assertIn("/connect", msg.body)
        self.assertIn("Unsubscribe", msg.body)

    def test_respects_unsubscribe_and_missing_email(self):
        self.user.profile.email_notifications = False
        self.user.profile.save()
        send_wearable_reconnect_email(self.user.id, 'oura')
        self.assertEqual(len(mail.outbox), 0)

        self.user.profile.email_notifications = True
        self.user.profile.save()
        self.user.email = ''
        self.user.save()
        send_wearable_reconnect_email(self.user.id, 'oura')
        self.assertEqual(len(mail.outbox), 0)

    def test_unknown_user_is_ignored(self):
        send_wearable_reconnect_email(999999, 'whoop')
        self.assertEqual(len(mail.outbox), 0)


class ConnectionStatusTests(WearableTestCase):
    def test_deactivated_connection_is_reported_as_needs_reconnect(self):
        self.make_connection(device_type='whoop', is_active=False)
        self.make_connection(device_type='strava', expired=False)
        token = str(AccessToken.for_user(self.user))

        resp = self.client.get(reverse('wearables:connection_status'), HTTP_AUTHORIZATION=f'Bearer {token}')

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data['whoop'])
        self.assertTrue(data['strava'])
        self.assertEqual(data['needs_reconnect'], ['whoop'])
        self.assertEqual([c['provider'] for c in data['connections']], ['strava'])


class AddWorkoutTests(WearableTestCase):
    def setUp(self):
        super().setUp()
        self.start = timezone.now() - timedelta(hours=3)

    def add(self, provider='Whoop', workout_id='1', name='Running', activity='running',
            minutes_later=0, duration=45, intensity=10):
        return add_workout(self.user, provider, workout_id, name, activity,
                           self.start + timedelta(minutes=minutes_later), duration, intensity)

    def points(self):
        return Profile.objects.get(user=self.user).score

    def test_new_workout_is_saved_and_scored(self):
        self.assertTrue(self.add())
        workout = Cardio.objects.get(user=self.user)
        self.assertEqual((workout.activity, workout.external_id, workout.duration), ('Whoop: Running', 'whoop_1', 45))
        self.assertEqual(workout.score, views.whoop_points('running', 45, 10))
        self.assertEqual(self.points(), workout.score)

    def test_sports_are_saved_as_sport(self):
        self.assertTrue(self.add(name='Tennis', activity='tennis'))
        self.assertEqual(Sport.objects.get(user=self.user).sport, 'Whoop: Tennis')
        self.assertFalse(Cardio.objects.exists())

    def test_resynced_workout_is_not_saved_or_scored_twice(self):
        self.add()
        self.assertFalse(self.add(minutes_later=30))
        self.assertEqual(Cardio.objects.count(), 1)
        self.assertEqual(self.points(), Cardio.objects.get().score)

    def test_same_workout_from_another_device_is_skipped(self):
        self.add()
        self.assertFalse(self.add(provider='Strava', workout_id='9', name='Run', activity='run', minutes_later=4))
        self.assertFalse(self.add(provider='Oura', workout_id='8', name='tennis', activity='tennis', minutes_later=-4))
        self.assertEqual(Cardio.objects.count() + Sport.objects.count(), 1)
        self.assertEqual(self.points(), Cardio.objects.get().score)

    def test_longer_recording_updates_the_workout_but_not_its_points(self):
        self.add(duration=45)
        points = self.points()
        self.assertFalse(self.add(provider='Strava', workout_id='9', name='Run', activity='run', duration=60))
        workout = Cardio.objects.get()
        self.assertEqual((workout.duration, workout.activity, workout.external_id), (60, 'Strava: Run', 'strava_9'))
        self.assertEqual(self.points(), points)

    def test_separate_workouts_on_the_same_day_are_both_saved(self):
        self.add()
        self.assertTrue(self.add(workout_id='2', minutes_later=60))
        self.assertEqual(Cardio.objects.count(), 2)

    def test_duplicate_window_is_five_minutes_either_side(self):
        self.add()
        self.assertFalse(self.add(workout_id='2', minutes_later=5))
        self.assertFalse(self.add(workout_id='3', minutes_later=-5))
        self.assertTrue(self.add(workout_id='4', minutes_later=6))
        self.assertTrue(self.add(workout_id='5', minutes_later=-6))
        self.assertEqual(Cardio.objects.count(), 3)

    def test_shorter_recording_does_not_shrink_the_workout(self):
        self.add(duration=60)
        self.assertFalse(self.add(provider='Strava', workout_id='9', name='Run', activity='run', duration=45))
        workout = Cardio.objects.get()
        self.assertEqual((workout.duration, workout.activity, workout.external_id), (60, 'Whoop: Running', 'whoop_1'))

    def test_longer_recording_of_a_different_type_is_left_alone(self):
        # Whoop sometimes reports one session as both a cardio and a sport workout
        self.add(name='Tennis', activity='tennis', duration=45)
        self.assertFalse(self.add(workout_id='2', duration=90))
        self.assertFalse(Cardio.objects.exists())
        self.assertEqual(Sport.objects.get().duration, 45)

    def test_other_users_workouts_are_not_duplicates(self):
        other = User.objects.create_user(username='other', password='pw')
        Profile.objects.create(user=other)
        add_workout(other, 'Whoop', '1', 'Running', 'running', self.start, 45, 10)
        self.assertTrue(self.add())
        self.assertEqual(Cardio.objects.filter(user=self.user).count(), 1)
        self.assertEqual(Profile.objects.get(user=other).score, Profile.objects.get(user=self.user).score)

    def test_strava_rows_saved_with_the_old_id_prefix_are_not_duplicated(self):
        Cardio.objects.create(user=self.user, activity='Strava: Run', date=self.start, duration=30,
                              score=130, external_id='Strava_77')
        self.assertFalse(self.add(provider='Strava', workout_id=77, name='Run', activity='run', duration=30))
        self.assertEqual(Cardio.objects.count(), 1)
        self.assertEqual(self.points(), 0)

    def test_points_are_added_to_the_existing_score(self):
        Profile.objects.filter(user=self.user).update(score=500)
        self.add()
        self.assertEqual(self.points(), 500 + Cardio.objects.get().score)

    def test_walks_are_saved_as_cardio(self):
        self.assertTrue(self.add(name='Walking', activity='walking', duration=50))
        workout = Cardio.objects.get()
        self.assertEqual(workout.activity, 'Whoop: Walking')
        self.assertEqual(workout.score, views.whoop_points('walking', 50, 10))


class WorkoutSyncTests(WearableTestCase):
    def test_oura_sync_saves_a_new_workout_once(self):
        self.make_connection(device_type='oura', expired=False)
        start = timezone.now() - timedelta(hours=3)
        payload = {"data": [{"id": "o-1", "activity": "running", "intensity": "hard",
                             "start_datetime": iso(start), "end_datetime": iso(start + timedelta(minutes=40))}]}
        self.patch_http(get={'return_value': FakeResponse(200, payload)})

        self.assertEqual(sync_oura_for_user(self.user, days_back=1)["workouts_added"], 1)
        self.assertEqual(sync_oura_for_user(self.user, days_back=1)["workouts_added"], 0)

        workout = Cardio.objects.get(user=self.user)
        self.assertEqual((workout.activity, workout.external_id, workout.duration), ('Oura: running', 'oura_o-1', 40))
        self.assertEqual(Profile.objects.get(user=self.user).score, views.oura_points('running', 40, 'hard'))

    def test_strava_sync_saves_a_new_activity(self):
        self.make_connection(device_type='strava', expired=False)
        payload = [{"id": 77, "type": "Run", "start_date": iso(timezone.now() - timedelta(hours=3)),
                    "moving_time": 1800, "average_speed": 3.5}]
        self.patch_http(get={'return_value': FakeResponse(200, payload)})

        self.assertEqual(sync_strava_for_user(self.user, days_back=1)["workouts_added"], 1)

        workout = Cardio.objects.get(user=self.user)
        self.assertEqual((workout.activity, workout.external_id, workout.duration), ('Strava: Run', 'strava_77', 30))
        self.assertEqual(Profile.objects.get(user=self.user).score, views.strava_points('Run', 30, 3.5))

    def test_whoop_cardio_and_sport_copies_of_one_workout_count_once(self):
        self.make_connection(expired=False)
        start = timezone.now() - timedelta(hours=3)
        records = [{"id": f"w-{sport_id}", "sport_id": sport_id, "start": iso(start),
                    "end": iso(start + timedelta(minutes=45)), "score": {"strain": 12.0}}
                   for sport_id in (48, 0)]     # Functional Fitness + Running
        self.patch_http(get={'return_value': FakeResponse(200, {"records": records})})

        self.assertEqual(sync_whoop_for_user(self.user, days_back=1)["workouts_added"], 1)
        self.assertEqual(Cardio.objects.count() + Sport.objects.count(), 1)

    def test_whoop_short_untimed_and_brief_walking_workouts_are_skipped(self):
        self.make_connection(expired=False)
        now = timezone.now()

        def record(workout_id, sport_id, hours_ago, minutes):
            start = now - timedelta(hours=hours_ago)
            return {"id": workout_id, "sport_id": sport_id, "start": iso(start),
                    "end": iso(start + timedelta(minutes=minutes)), "score": None}

        records = [record('short', 0, 10, 9), record('stroll', 63, 8, 40), record('ruck', 52, 6, 50),
                   {"id": 'open', "sport_id": 0, "start": iso(now - timedelta(hours=4)), "end": None}]
        self.patch_http(get={'return_value': FakeResponse(200, {"records": records})})

        self.assertEqual(sync_whoop_for_user(self.user, days_back=1)["workouts_added"], 1)
        workout = Cardio.objects.get()
        self.assertEqual((workout.activity, workout.external_id), ('Whoop: Hiking/Rucking', 'whoop_ruck'))
        self.assertEqual(workout.score, views.whoop_points('hikingrucking', 50, 0))

    def test_oura_short_workouts_and_brief_walks_are_skipped(self):
        self.make_connection(device_type='oura', expired=False)
        now = timezone.now()

        def workout(workout_id, activity, hours_ago, minutes):
            start = now - timedelta(hours=hours_ago)
            return {"id": workout_id, "activity": activity, "intensity": "easy",
                    "start_datetime": iso(start), "end_datetime": iso(start + timedelta(minutes=minutes))}

        payload = {"data": [workout('short', 'running', 10, 20), workout('stroll', 'walking', 8, 40),
                            workout('walk', 'walking', 6, 50)]}
        self.patch_http(get={'return_value': FakeResponse(200, payload)})

        self.assertEqual(sync_oura_for_user(self.user, days_back=1)["workouts_added"], 1)
        self.assertEqual(Cardio.objects.get().external_id, 'oura_walk')

    def test_strava_short_or_untimed_activities_are_skipped(self):
        self.make_connection(device_type='strava', expired=False)
        now = timezone.now()
        payload = [{"id": 1, "type": "Run", "start_date": iso(now - timedelta(hours=5)), "moving_time": 540},
                   {"id": 2, "type": "Run", "start_date": iso(now - timedelta(hours=3)), "moving_time": None},
                   {"id": 3, "type": "Tennis", "start_date": iso(now - timedelta(hours=1)), "moving_time": 3600}]
        self.patch_http(get={'return_value': FakeResponse(200, payload)})

        self.assertEqual(sync_strava_for_user(self.user, days_back=1)["workouts_added"], 1)
        self.assertEqual(Sport.objects.get().external_id, 'strava_3')
        self.assertFalse(Cardio.objects.exists())


class TokenCheckTests(WearableTestCase):
    def test_token_outside_the_refresh_buffer_is_not_refreshed(self):
        self.make_connection(expires_at=timezone.now() + timedelta(minutes=3))
        post, get = self.patch_http(get={'return_value': FakeResponse(200, {"records": []})})
        sync_whoop_for_user(self.user, days_back=1)
        post.assert_not_called()
        self.assertEqual(get.call_args.kwargs['headers'], {'Authorization': 'Bearer A1'})

    def test_connection_deactivated_by_another_sync_is_not_refreshed(self):
        conn = self.make_connection(expired=True)
        stale = WearableConnection.objects.get(pk=conn.pk)
        WearableConnection.objects.filter(pk=conn.pk).update(is_active=False)
        post, _ = self.patch_http()

        with self.assertRaises(TokenRefreshError) as ctx:
            ensure_fresh_token(stale, token_url='https://example/token', client_id='c',
                               client_secret='s', provider_label='Whoop')

        self.assertTrue(ctx.exception.deactivated)
        post.assert_not_called()

    def test_refresh_without_a_new_refresh_token_keeps_the_current_one(self):
        conn = self.make_connection(device_type='strava', expired=True)
        self.patch_http(post={'return_value': FakeResponse(200, {"access_token": "SA2"})},
                        get={'return_value': FakeResponse(200, [])})

        sync_strava_for_user(self.user, days_back=1)

        conn.refresh_from_db()
        self.assertEqual((conn.access_token, conn.refresh_token), ('SA2', 'R1'))
        self.assertGreater(conn.expires_at, timezone.now() + timedelta(minutes=55))

    def test_oura_and_strava_401_from_data_api_force_refresh_on_next_sync(self):
        for device_type, sync, empty in (('oura', sync_oura_for_user, {"data": []}),
                                         ('strava', sync_strava_for_user, [])):
            with self.subTest(device_type):
                conn = self.make_connection(device_type=device_type, expired=False)
                post, _ = self.patch_http(post={'return_value': FakeResponse(200, REFRESH_OK)},
                                          get={'side_effect': [FakeResponse(401, {"error": "unauthorized"}),
                                                               FakeResponse(200, empty)]})

                with self.assertRaisesMessage(Exception, "401"):
                    sync(self.user, days_back=1)
                post.assert_not_called()
                conn.refresh_from_db()
                self.assertLessEqual(conn.expires_at, timezone.now())
                self.assertTrue(conn.is_active)

                sync(self.user, days_back=1)
                post.assert_called_once()
                conn.refresh_from_db()
                self.assertEqual(conn.access_token, 'A2')

    def test_sync_endpoints_require_a_valid_bearer_token(self):
        valid = str(AccessToken.for_user(self.user))
        for name in ('wearables:sync_oura', 'wearables:sync_strava', 'wearables:sync_whoop',
                     'wearables:sync_garmin'):
            with self.subTest(name):
                self.assertEqual(self.client.post(reverse(name)).status_code, 401)
                for header in ('Bearer not-a-jwt', f'Token {valid}', 'Bearer '):
                    resp = self.client.post(reverse(name), HTTP_AUTHORIZATION=header)
                    self.assertEqual(resp.status_code, 401, header)
                # authenticated but not connected: past the auth check
                resp = self.client.post(reverse(name), HTTP_AUTHORIZATION=f'Bearer {valid}')
                if name == 'wearables:sync_garmin':      # has nothing to sync, so nothing to refuse
                    self.assertEqual(resp.status_code, 200)
                    continue
                self.assertEqual(resp.status_code, 400)
                self.assertIn('not connected', resp.json()['error'].lower())

    def test_token_for_a_deleted_user_is_rejected(self):
        token = str(AccessToken.for_user(self.user))
        self.user.delete()
        resp = self.client.post(reverse('wearables:sync_whoop'), HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(resp.status_code, 401)


PROVIDERS = ('oura', 'strava', 'whoop', 'garmin')
TOKEN_OK = {"access_token": "A9", "refresh_token": "R9", "expires_in": 3600,
            "user_id": 777, "athlete": {"id": 777}}


class OAuthStateTests(WearableTestCase):
    """The callback links whoever the state names, so it must only accept a state we issued."""

    def setUp(self):
        super().setUp()
        self.other = User.objects.create_user(username='other', password='pw')

    def callback(self, provider, state):
        return self.client.get(reverse(f'wearables:{provider}_callback'), {'code': 'c', 'state': state})

    def bad_states(self, provider):
        """States that name self.user but were not issued to them for this provider just now."""
        other_provider = next(p for p in PROVIDERS if p != provider)
        # someone else's genuine state, with the payload swapped for one naming self.user
        _, signature = views.make_state(self.other, provider).split(':', 1)
        payload = signing.b64_encode(json.dumps({"user": self.user.id, "provider": provider}).encode()).decode()
        with mock.patch('django.core.signing.time.time', return_value=time.time() - views.STATE_MAX_AGE - 1):
            expired = views.make_state(self.user, provider)
        self.assertEqual(signing.loads(expired, salt=views.STATE_SALT)['user'], self.user.id)  # only its age is wrong
        return {
            'plain user id': str(self.user.id),
            'old whoop format': f'abc_{self.user.id}',
            'edited': f'{payload}:{signature}',
            'expired': expired,
            'other provider': views.make_state(self.user, other_provider),
        }

    def test_state_from_the_connect_view_links_that_user(self):
        post, get = self.patch_http(post={'return_value': FakeResponse(200, TOKEN_OK)},
                                    get={'return_value': FakeResponse(200, {"id": "777", "userId": "777"})})
        for provider in PROVIDERS:
            with self.subTest(provider):
                resp = self.client.get(reverse(f'wearables:{provider}_connect'),
                                       HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(self.user)}')
                state = parse_qs(urlsplit(resp.json()['auth_url']).query)['state'][0]

                self.assertEqual(self.callback(provider, state).status_code, 302)
                conn = WearableConnection.objects.get(device_type=provider)
                self.assertEqual(conn.user, self.user)
                self.assertEqual(conn.access_token, 'A9')

    def test_forged_or_stale_state_is_rejected_before_contacting_the_provider(self):
        post, get = self.patch_http()
        for provider in PROVIDERS:
            self.make_connection(device_type=provider)
            for label, state in self.bad_states(provider).items():
                with self.subTest(provider=provider, state=label):
                    before = list(WearableConnection.objects.order_by('id').values())
                    self.assertEqual(self.callback(provider, state).status_code, 400)
                    post.assert_not_called()
                    get.assert_not_called()
                    self.assertEqual(list(WearableConnection.objects.order_by('id').values()), before)


def garmin_activity(activity_type='RUNNING', minutes=30, hours_ago=3, summary_id='g-1', **extra):
    start = timezone.now() - timedelta(hours=hours_ago)
    return {"summaryId": summary_id, "activityId": 5001, "activityType": activity_type,
            "startTimeInSeconds": int(start.timestamp()), "durationInSeconds": minutes * 60,
            "averageSpeedInMetersPerSecond": 3.5, **extra}


class GarminTests(WearableTestCase):
    def auth(self):
        return {'HTTP_AUTHORIZATION': f'Bearer {AccessToken.for_user(self.user)}'}

    def connect(self):
        """Go through the connect view; returns the query of the link the user is sent to."""
        resp = self.client.get(reverse('wearables:garmin_connect'), **self.auth())
        url = urlsplit(resp.json()['auth_url'])
        self.assertEqual(f'{url.scheme}://{url.netloc}{url.path}', 'https://connect.garmin.com/oauth2Confirm')
        return {key: values[0] for key, values in parse_qs(url.query).items()}

    def callback(self, state, token=None, user_id_response=None):
        token = token or {"access_token": "GA", "refresh_token": "GR", "expires_in": 86400}
        post, get = self.patch_http(
            post={'return_value': FakeResponse(200, token)},
            get={'return_value': user_id_response or FakeResponse(200, {"userId": "garmin-user"})})
        return self.client.get(reverse('wearables:garmin_callback'), {'code': 'c', 'state': state}), post, get

    def push(self, body, query='?token=test-garmin_webhook_token'):
        """Send the webhook what Garmin would."""
        return self.client.post(reverse('wearables:garmin_webhook') + query, json.dumps(body),
                                content_type='application/json')

    def run_queued_syncs(self, **kwargs):
        """Run what the webhook queues straight away instead of via the Celery broker."""
        kwargs.setdefault('side_effect', tasks.sync_garmin_ping)
        return mock.patch.object(tasks.sync_garmin_ping, 'delay', **kwargs)

    def test_callback_proves_it_started_the_connect_with_pkce(self):
        query = self.connect()
        self.assertEqual((query['response_type'], query['code_challenge_method']), ('code', 'S256'))

        resp, post, get = self.callback(query['state'])

        self.assertEqual(resp.status_code, 302)
        sent = post.call_args.kwargs['data']
        self.assertEqual(post.call_args.args[0], views.GARMIN_TOKEN_URL)
        self.assertEqual((sent['grant_type'], sent['code'], sent['redirect_uri']),
                         ('authorization_code', 'c', query['redirect_uri']))
        # Garmin accepts the code only if the verifier hashes to the challenge in the connect link
        self.assertRegex(sent['code_verifier'], r'^[A-Za-z0-9._~-]{43,128}$')
        digest = hashlib.sha256(sent['code_verifier'].encode()).digest()
        self.assertEqual(base64.urlsafe_b64encode(digest).rstrip(b'=').decode(), query['code_challenge'])

    def test_connect_refuses_to_build_a_link_without_credentials(self):
        for name in ('GARMIN_CLIENT_ID', 'GARMIN_CLIENT_SECRET'):
            with self.subTest(name), mock.patch.object(views, name, None), self.assertLogs(views.logger, 'ERROR'):
                resp = self.client.get(reverse('wearables:garmin_connect'), **self.auth())
                self.assertEqual(resp.status_code, 500)
                self.assertNotIn('auth_url', resp.json())

    def test_callback_without_a_code_logs_what_garmin_sent(self):
        post, get = self.patch_http()
        with self.assertLogs(views.logger, 'WARNING') as logs:
            resp = self.client.get(reverse('wearables:garmin_callback'),
                                   {'error': 'invalid_client', 'state': 'whatever'})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("['error', 'state']", logs.output[0])
        self.assertIn('invalid_client', logs.output[0])
        self.assertNotIn('whatever', logs.output[0])
        post.assert_not_called()

    def test_each_connect_attempt_has_its_own_verifier(self):
        other = User.objects.create_user(username='other', password='pw')
        self.assertNotEqual(views.garmin_code_verifier(views.make_state(self.user, 'garmin')),
                            views.garmin_code_verifier(views.make_state(other, 'garmin')))

    def test_callback_saves_the_link_and_asks_for_nothing_else(self):
        long_token = 'x' * 2000      # Garmin access tokens are JWTs, far longer than the other providers'
        resp, post, get = self.callback(self.connect()['state'], token={
            "access_token": long_token, "refresh_token": "GR", "expires_in": 86400})

        conn = WearableConnection.objects.get(user=self.user, device_type='garmin')
        self.assertEqual((conn.access_token, conn.refresh_token, conn.external_user_id),
                         (long_token, 'GR', 'garmin-user'))
        self.assertGreater(conn.expires_at, timezone.now() + timedelta(hours=23))
        # Garmin refuses requests for past workouts on our plan, so only the user ID is read
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], 'https://apis.garmin.com/wellness-api/rest/user/id')

    def test_callback_without_a_garmin_user_id_saves_nothing(self):
        resp, post, get = self.callback(self.connect()['state'], user_id_response=FakeResponse(500, text='oops'))
        self.assertEqual(resp.status_code, 502)
        self.assertFalse(WearableConnection.objects.exists())

    def test_callback_survives_garmin_being_unreachable(self):
        state = self.connect()['state']
        self.patch_http(post={'side_effect': requests.ConnectionError('down')})
        resp = self.client.get(reverse('wearables:garmin_callback'), {'code': 'c', 'state': state})
        self.assertEqual(resp.status_code, 502)
        self.assertFalse(WearableConnection.objects.exists())

    def test_a_garmin_account_is_linked_to_one_user_at_a_time(self):
        other = User.objects.create_user(username='other', password='pw')
        WearableConnection.objects.create(user=other, device_type='garmin', access_token='a', refresh_token='r',
                                          expires_at=timezone.now(), external_user_id='garmin-user')
        self.callback(self.connect()['state'])
        self.assertEqual([c.user for c in WearableConnection.objects.filter(external_user_id='garmin-user')],
                         [self.user])

    def test_a_pushed_run_is_saved_and_scored_once(self):
        # A push is the workout itself, so our token being expired doesn't matter
        self.make_connection(device_type='garmin', expired=True)
        post, get = self.patch_http()
        activities = [garmin_activity('TRAIL_RUNNING')]

        self.assertEqual(views.sync_garmin_for_user(self.user, activities)["workouts_added"], 1)
        self.assertEqual(views.sync_garmin_for_user(self.user, activities)["workouts_added"], 0)

        workout = Cardio.objects.get(user=self.user)
        self.assertEqual((workout.activity, workout.external_id, workout.duration),
                         ('Garmin: Trail Running', 'garmin_g-1', 30))
        self.assertLess(abs(workout.date - (timezone.now() - timedelta(hours=3))), timedelta(seconds=5))
        self.assertEqual(Profile.objects.get(user=self.user).score, views.strava_points('running', 30, 3.5))
        self.assertIsNotNone(WearableConnection.objects.get().last_sync)
        post.assert_not_called()
        get.assert_not_called()

    def test_a_push_skips_what_should_not_score(self):
        self.make_connection(device_type='garmin', expired=False)
        activities = [
            garmin_activity(minutes=9, summary_id='short'),
            garmin_activity('WALKING', minutes=40, summary_id='stroll', hours_ago=5),
            garmin_activity('CYCLING', summary_id='leg', hours_ago=7, parentSummaryId='whole'),
            garmin_activity(summary_id='imported', hours_ago=24 * 30),
            {"summaryId": "no-start", "activityType": "RUNNING", "durationInSeconds": 3600},
            garmin_activity('TENNIS', minutes=60, summary_id='tennis', hours_ago=9),
        ]

        self.assertEqual(views.sync_garmin_for_user(self.user, activities)["workouts_added"], 1)
        self.assertFalse(Cardio.objects.exists())
        self.assertEqual(Sport.objects.get().sport, 'Garmin: Tennis')

    def test_one_push_saves_each_linked_users_workouts_and_ignores_strangers(self):
        other = User.objects.create_user(username='other', password='pw')
        self.make_connection(device_type='garmin', external_user_id='garmin-user')
        self.make_connection(device_type='garmin', external_user_id='garmin-other', user=other)
        # A link with no Garmin ID must not collect activities that name nobody
        self.make_connection(device_type='garmin', external_user_id=None,
                             user=User.objects.create_user(username='no-id', password='pw'))

        with self.run_queued_syncs() as delay, self.assertLogs(views.logger, 'WARNING') as logs:
            resp = self.push({"activities": [
                garmin_activity(summary_id='run', userId='garmin-user'),
                garmin_activity(summary_id='stranger', userId='stranger'),
                garmin_activity('CYCLING', summary_id='ride', userId='garmin-other'),
                garmin_activity('ROWING', summary_id='row', hours_ago=8, userId='garmin-user'),
                garmin_activity(summary_id='nobody'),
            ]})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(delay.call_count, 2)      # one task per linked user, not per workout
        self.assertEqual(sorted(Cardio.objects.values_list('user__username', 'external_id')),
                         [('other', 'garmin_ride'), ('whooper', 'garmin_row'), ('whooper', 'garmin_run')])
        self.assertEqual(len(logs.output), 2)      # the stranger and the nobody are on record

    def test_webhook_without_the_right_token_reads_nothing(self):
        self.make_connection(device_type='garmin', external_user_id='garmin-user')
        body = {"activities": [garmin_activity(userId='garmin-user')],
                "deregistrations": [{"userId": "garmin-user"}]}
        with self.run_queued_syncs() as delay:
            for query in ('', '?token=', '?token=wrong', '?token=test-garmin_webhook_toke\u00f1'):
                with self.subTest(query):
                    self.assertEqual(self.push(body, query).status_code, 403)
            # With no token set on the server, nothing may count as a match
            for unset in (None, ''):
                for query in ('', '?token=', '?token=None'):
                    with self.subTest(unset=unset, query=query), \
                            mock.patch.object(views, 'GARMIN_WEBHOOK_TOKEN', unset), \
                            self.assertLogs(views.logger, 'ERROR'):
                        self.assertEqual(self.push(body, query).status_code, 403)
        delay.assert_not_called()
        self.assertFalse(Cardio.objects.exists())
        self.assertTrue(WearableConnection.objects.exists())

    def test_a_push_that_cannot_be_queued_is_an_error_and_can_be_sent_again(self):
        other = User.objects.create_user(username='other', password='pw')
        self.make_connection(device_type='garmin', external_user_id='garmin-user')
        self.make_connection(device_type='garmin', external_user_id='garmin-other', user=other)
        body = {"activities": [garmin_activity(summary_id='run', userId='garmin-user'),
                               garmin_activity(summary_id='ride', userId='garmin-other')]}
        self.client.raise_request_exception = False

        def broker_goes_down(user_id, activities):
            if user_id == other.id:
                raise ConnectionError('broker down')
            tasks.sync_garmin_ping(user_id, activities)

        # Garmin sends a workout once unless we fail, so a 200 here would lose the second one
        with self.run_queued_syncs(side_effect=broker_goes_down):
            self.assertEqual(self.push(body).status_code, 500)
        self.assertEqual(Cardio.objects.count(), 1)

        with self.run_queued_syncs():
            self.assertEqual(self.push(body).status_code, 200)
        self.assertEqual(sorted(Cardio.objects.values_list('external_id', flat=True)), ['garmin_ride', 'garmin_run'])
        self.assertEqual(Profile.objects.get(user=self.user).score, views.strava_points('running', 30, 3.5))

    def test_webhook_answers_200_to_notices_it_does_not_use(self):
        self.make_connection(device_type='garmin', external_user_id='garmin-user')
        with self.run_queued_syncs() as delay:
            resp = self.push({"userPermissionsChange": [{"userId": "garmin-user"}]})
        self.assertEqual(resp.status_code, 200)
        delay.assert_not_called()

    def test_webhook_ignores_pushes_for_a_deactivated_link(self):
        self.make_connection(device_type='garmin', is_active=False, external_user_id='garmin-user')
        with self.run_queued_syncs() as delay:
            resp = self.push({"activities": [garmin_activity(userId='garmin-user')]})
        self.assertEqual(resp.status_code, 200)
        delay.assert_not_called()

    def test_deregistration_removes_only_that_garmin_link(self):
        other = User.objects.create_user(username='other', password='pw')
        self.make_connection(device_type='garmin', external_user_id='garmin-user')
        self.make_connection(device_type='whoop', external_user_id='garmin-user')
        self.make_connection(device_type='garmin', external_user_id=None, user=other)
        for body in ({"deregistrations": [{}]}, {"deregistrations": [{"userId": "garmin-user"}]}):
            self.assertEqual(self.push(body).status_code, 200)
        self.assertEqual([(c.user, c.device_type) for c in WearableConnection.objects.order_by('id')],
                         [(self.user, 'whoop'), (other, 'garmin')])

    def test_disconnect_tells_garmin_and_removes_the_link(self):
        self.make_connection(device_type='garmin', expired=False)
        with mock.patch.object(views.requests, 'delete', return_value=FakeResponse(204)) as delete:
            resp = self.client.post(reverse('wearables:garmin_disconnect'), **self.auth())

        self.assertEqual(resp.json()['message'], 'Disconnected 1 Garmin connection(s)')
        self.assertEqual(delete.call_args.args[0], 'https://apis.garmin.com/wellness-api/rest/user/registration')
        self.assertEqual(delete.call_args.kwargs['headers'], {'Authorization': 'Bearer A1'})
        self.assertFalse(WearableConnection.objects.exists())

    def test_disconnect_removes_the_link_even_if_garmin_cannot_be_told(self):
        for is_active in (True, False):
            with self.subTest(is_active=is_active):
                self.make_connection(device_type='garmin', expired=False, is_active=is_active)
                with mock.patch.object(views.requests, 'delete', side_effect=requests.Timeout('slow')):
                    resp = self.client.post(reverse('wearables:garmin_disconnect'), **self.auth())
                self.assertEqual(resp.status_code, 200)
                self.assertFalse(WearableConnection.objects.exists())

    def test_sync_button_says_workouts_arrive_on_their_own(self):
        self.make_connection(device_type='garmin', expired=True)
        post, get = self.patch_http()
        resp = self.client.post(reverse('wearables:sync_garmin'), **self.auth())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual((resp.json()['workouts_added'], resp.json()['message']),
                         (0, 'New Garmin workouts appear automatically'))
        post.assert_not_called()
        get.assert_not_called()

    def test_periodic_sync_keeps_the_garmin_token_alive_without_pulling(self):
        conn = self.make_connection(device_type='garmin', expired=True)
        post, get = self.patch_http(post={'return_value': FakeResponse(200, REFRESH_OK)})

        tasks.sync_user_wearables(self.user.id)
        tasks.sync_user_wearables(self.user.id)      # still fresh: no second refresh

        post.assert_called_once()
        get.assert_not_called()
        conn.refresh_from_db()
        self.assertEqual((conn.access_token, conn.refresh_token), ('A2', 'R2'))

    def test_garmin_types_are_scored_under_the_names_the_points_lists_know(self):
        for garmin_type, expected in {
            'RUNNING': 'running', 'TREADMILL_RUNNING': 'running', 'VIRTUAL_RUN': 'running',
            'INDOOR_CYCLING': 'cycling', 'MOUNTAIN_BIKING': 'cycling', 'VIRTUAL_RIDE': 'cycling',
            'LAP_SWIMMING': 'swimming', 'INDOOR_ROWING': 'rowing', 'INDOOR_CARDIO': 'hiit',
            'STRENGTH_TRAINING': 'strengthtraining', 'JUMP_ROPE': 'jumprope', 'YOGA': 'yoga',
            'CASUAL_WALKING': 'walking', 'HIKING': 'hiking',
        }.items():
            with self.subTest(garmin_type):
                kind = views.garmin_activity(garmin_type)
                self.assertEqual(kind, expected)
                self.assertTrue(kind in views.CARDIO or kind in views.EXCLUDED_ACTIVITIES)
        # sports, and types that only look like cardio, are left alone
        for garmin_type in ('TENNIS', 'MOTORCYCLING_V2', 'HORSEBACK_RIDING'):
            self.assertNotIn(views.garmin_activity(garmin_type), views.CARDIO)

    def test_status_reports_garmin(self):
        self.make_connection(device_type='garmin', expired=False)
        data = self.client.get(reverse('wearables:connection_status'), **self.auth()).json()
        self.assertTrue(data['garmin'])
        self.assertEqual([c['provider'] for c in data['connections']], ['garmin'])
