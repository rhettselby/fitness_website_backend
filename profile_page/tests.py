"""Tests for the personal records and trophies on the profile."""

from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework_simplejwt.tokens import AccessToken

from fitness.models import Exercise, Gym, GymSet
from groups.models import WeeklyScore


class ProfileStatsTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username="alice", password="pw")
        self.bob = User.objects.create_user(username="bob", password="pw")

    def log(self, user, name, *sets):
        """A gym workout with one exercise: log(alice, "Squat", (5, 225), (5, 235))."""
        gym = Gym.objects.create(user=user, activity="Workout")
        exercise, _ = Exercise.objects.get_or_create(name=name, user=None)
        for number, (reps, weight) in enumerate(sets, 1):
            GymSet.objects.create(
                gym=gym, exercise=exercise, exercise_order=1, set_number=number, reps=reps, weight=weight
            )

    def finish_week(self, week_start, **scores):
        """Archives a leaderboard week: finish_week(date(2026, 12, 21), alice=300, bob=120)."""
        for username, score in scores.items():
            WeeklyScore.objects.create(
                user=User.objects.get(username=username), week_start=week_start, score=score
            )

    def profile(self, user):
        res = self.client.get(
            "/api/profile/profile-jwt/", HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}"
        )
        self.assertEqual(res.status_code, 200)
        return res.json()

    # --- records

    def test_the_heaviest_set_is_the_record(self):
        self.log(self.alice, "Squat", (5, 225), (3, 245))
        self.log(self.alice, "Squat", (8, 205))

        self.assertEqual(self.profile(self.alice)["records"], [{"name": "Squat", "reps": 3, "weight": 245}])

    def test_equal_weights_go_to_the_set_with_more_reps(self):
        self.log(self.alice, "Bench Press", (5, 185), (8, 185), (6, 185))

        self.assertEqual(
            self.profile(self.alice)["records"], [{"name": "Bench Press", "reps": 8, "weight": 185}]
        )

    def test_bodyweight_exercises_go_by_reps(self):
        self.log(self.alice, "Pull Up", (8, 0), (12, 0), (10, 0))

        self.assertEqual(self.profile(self.alice)["records"], [{"name": "Pull Up", "reps": 12, "weight": 0}])

    def test_only_the_5_most_logged_exercises_have_a_record_most_logged_first(self):
        for times, name in enumerate(["Curl", "Row", "Dip", "Squat", "Lunge", "Plank"], 1):
            self.log(self.alice, name, *[(5, 100)] * times)

        names = [record["name"] for record in self.profile(self.alice)["records"]]

        self.assertEqual(names, ["Plank", "Lunge", "Squat", "Dip", "Row"])

    def test_another_users_sets_are_left_out(self):
        self.log(self.alice, "Squat", (5, 225))
        self.log(self.bob, "Squat", (5, 405))
        self.log(self.bob, "Deadlift", (5, 495))

        self.assertEqual(self.profile(self.alice)["records"], [{"name": "Squat", "reps": 5, "weight": 225}])

    # --- trophies

    def test_wins_and_the_best_finish_come_from_finished_weeks(self):
        self.finish_week(date(2026, 12, 7), alice=100, bob=300)
        self.finish_week(date(2026, 12, 14), alice=400, bob=300)
        self.finish_week(date(2026, 12, 21), bob=300)  # a week Alice sat out

        self.assertEqual(self.profile(self.alice)["trophies"], {"wins": 1, "best_rank": 1})
        self.assertEqual(self.profile(self.bob)["trophies"], {"wins": 2, "best_rank": 1})

    def test_a_tie_for_first_is_a_win_for_both(self):
        self.finish_week(date(2026, 12, 21), alice=300, bob=300)

        self.assertEqual(self.profile(self.alice)["trophies"], {"wins": 1, "best_rank": 1})
        self.assertEqual(self.profile(self.bob)["trophies"], {"wins": 1, "best_rank": 1})

    def test_a_user_who_never_won_has_their_best_finish(self):
        User.objects.create_user(username="carol", password="pw")
        self.finish_week(date(2026, 12, 14), alice=100, bob=300, carol=300)  # behind a tie for first
        self.finish_week(date(2026, 12, 21), alice=200, bob=300)

        self.assertEqual(self.profile(self.alice)["trophies"], {"wins": 0, "best_rank": 2})

    def test_a_new_user_has_no_records_and_no_trophies(self):
        self.log(self.bob, "Squat", (5, 225))
        self.finish_week(date(2026, 12, 21), bob=300)

        profile = self.profile(self.alice)

        self.assertEqual(profile["records"], [])
        self.assertEqual(profile["trophies"], {"wins": 0, "best_rank": None})
