from django.utils import timezone
from django.utils.dateparse import parse_datetime
import json
from django.db import transaction
from django.db.models import F, OuterRef, Q, Subquery
from django.http import JsonResponse
from django.shortcuts import render, redirect
from .models import Booze, Cardio, Exercise, Gym, GymSet, Comment, Like, Sport, Workout
from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import csrf_exempt
from .forms import BoozeForm, GymForm, CardioForm, CommentForm, SportForm
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from django.shortcuts import get_object_or_404 #attemps to get an object, if it cant, then it raises an http 404 instead of server crashing
from django.contrib.auth import authenticate
from rest_framework_simplejwt.tokens import AccessToken
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from django.contrib.auth.models import User
from notifications.tasks import send_comment_notification
from django.core.cache import cache
import cloudinary.uploader
from groups.tasks import VERIFIABLE_WORKOUTS, verify_workout_image
from profile_page.models import Profile
from users.tasks import delete_cloudinary_photos
from .voice import VoiceServiceError, parse_workout, transcribe



EXCLUDED_ACTIVITIES = ["walk", "walking", "hike", "hiking", "surf", "surfing", "soccer", "dancing", "dance"]
##### Helper function to calculate points for a workout #####
def points(workout_type:str, activity:str, duration:float):

    points = 100
    if workout_type == "cardio":
        if activity.lower() not in EXCLUDED_ACTIVITIES:
            points += duration
        else:
            points = points // 2

    elif workout_type == "gym":
        points = 150
    
    elif workout_type == "sport":
        points = 100
    
    elif workout_type == "booze":
        points = 20
        points += (2 * duration)

    integer_points = int(points)
    return integer_points


def add_points(user, score):
    """Add a new workout's points to the user's profile.

    The database does the addition, so a change made at the same moment (the weekly reset,
    a photo bonus) isn't overwritten. Call this last inside the workout's transaction: it
    locks the profile row, which shouldn't be held while a photo uploads.
    """
    if not Profile.objects.filter(user=user).update(score=F("score") + score):
        Profile.objects.create(user=user, score=score)


def exercise_problem(exercises):
    """What is wrong with the exercises sent to add/gym, or None if they can be saved."""
    if not isinstance(exercises, list):
        return "exercises must be a list"
    for exercise in exercises:
        name = exercise.get("name") if isinstance(exercise, dict) else None
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 75:
            return "Each exercise needs a name of 75 characters or fewer"
        sets = exercise.get("sets")
        if not isinstance(sets, list) or not sets:
            return f"{name.strip()} needs at least one set"
        for s in sets:
            reps, weight = (s.get("reps"), s.get("weight")) if isinstance(s, dict) else (None, None)
            # type() rather than isinstance(), which would let True through as 1
            if type(reps) is not int or not 1 <= reps <= 9999:
                return f"{name.strip()}: reps must be a whole number from 1 to 9,999"
            if type(weight) not in (int, float) or not 0 <= weight <= 9999:
                return f"{name.strip()}: weight must be a number from 0 to 9,999"
    return None


def save_sets(gym, exercises):
    """Save each set of a gym workout as a row, in 2 queries (3 with new exercises)."""
    if not exercises:
        return
    # Names match ignoring capitals. One that matches nothing becomes the user's own exercise.
    known = {e.name.lower(): e for e in Exercise.objects.filter(Q(user=None) | Q(user=gym.user))}
    new_names = {}
    for exercise in exercises:
        name = exercise["name"].strip()
        if name.lower() not in known:
            new_names.setdefault(name.lower(), name)
    for created in Exercise.objects.bulk_create(Exercise(name=name, user=gym.user) for name in new_names.values()):
        known[created.name.lower()] = created

    GymSet.objects.bulk_create(
        GymSet(
            gym=gym,
            exercise=known[exercise["name"].strip().lower()],
            exercise_order=order,
            set_number=number,
            reps=s["reps"],
            weight=s["weight"],
        )
        for order, exercise in enumerate(exercises, 1)
        for number, s in enumerate(exercise["sets"], 1)
    )


def gym_json(gym):
    """A gym workout as add/gym returns it."""
    return {
        "id": gym.id,
        "user": {
            "id" : gym.user_id,
            "username": gym.user.username,
        },
        "activity": gym.activity,
        "date": gym.date.isoformat(),
        "comment_count": gym.comment_count,
        "score": gym.score,
        "exercises": gym.exercises,
        "image_url": gym.image.url if gym.image else None,
    }


### Helper function for JWT Authentication
def get_user_from_token(request):
    auth_header = request.headers.get('Authorization', '')

    if not auth_header.startswith('Bearer '):
        return None
    
    token = auth_header.split(' ')[1]

    try:
        access_token = AccessToken(token)
        user_id = access_token['user_id']
        return User.objects.get(id=user_id)
    except (InvalidToken, TokenError, User.DoesNotExist):
        return None
    
#####JSON_Version#####

@login_required(login_url="/users/login/")
def workout_log_api(request):
    user = request.user
    cardio = Cardio.objects.filter(user = user).order_by('-date')
    gym = Gym.objects.filter(user = user).order_by('-date')
    workout_list = []
    workout_list.extend(cardio) 
    workout_list = sorted(workout_list, key=lambda w: w.date, reverse=True)

    return JsonResponse({"workouts": [
    {
        "id": w.id,
        "type": "cardio" if isinstance(w, Cardio) else "gym",
        "activity": w.activity,
        "date": w.date.isoformat(),
    } for w in workout_list
]})

            
## JWT Authentication Version

@csrf_exempt
def add_gym_api_jwt(request):

    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Only Post Allowed"}, status = 405)
    
    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"success": False, "error": "Authentication Required"}, status = 401)
    


    #Retrieve User inputed Exercises
    body = request.POST
    try:
        exercises = json.loads(body.get('exercises', '[]'))
    except json.JSONDecodeError:
        exercises = None
    problem = exercise_problem(exercises)
    if problem:
        return JsonResponse({"success": False, "error": problem}, status = 400)

    form = GymForm(body)

    if form.is_valid():
        obj = form.save(commit=False)
        obj.user = user

        # The Gym tab sends when the workout started. If that workout is already saved, this is
        # a retry (the first answer never arrived), so return it and add no points.
        if obj.started_at:
            saved = Gym.objects.filter(user=user, started_at=obj.started_at).first()
            if saved:
                return JsonResponse({"success": True, "gym": gym_json(saved), "message": "Gym workout already added"})

        if 'image' in request.FILES:
            obj.image = request.FILES['image']

        workout_type = "gym"
        activity = obj.activity
        duration = 0

        #add score and exercises to workout object
        obj.score = points(workout_type, activity, duration)
        obj.exercises = exercises

        # The workout, its sets and its points are saved together or not at all.
        with transaction.atomic():
            obj.save()
            save_sets(obj, exercises)
            add_points(user, obj.score)

        if obj.image:
            verify_workout_image.delay(obj.image.url, obj.activity, "gym", obj.id, obj.user.id)

        return JsonResponse({
            "success": True,
            "gym": gym_json(obj),
            "message": "Gym workout added successfully"
        }, status = 201)
    
    return JsonResponse (
        {
        "success": False, "errors": form.errors,
        },
        status = 400)


### JWT Authentication Version

@csrf_exempt
def add_cardio_api_jwt(request):
    if request.method != "POST":
        return JsonResponse ({ "success": False, "error": "Only Post Allowed"}, status = 405)

    #getting user from JWT Token
    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"success": False, "error": "Authentication required"}, status=401)
    
    #image requires POST
    body = request.POST
    form = CardioForm(body)

    if form.is_valid():
        obj = form.save(commit=False)
        obj.user = user

        if 'image' in request.FILES:
            obj.image = request.FILES['image']

        workout_type = "cardio"
        activity = obj.activity
        duration = obj.duration

        score = points(workout_type, activity, duration)
        obj.score = score
        # The workout and its points are saved together or not at all.
        with transaction.atomic():
            obj.save()
            add_points(user, score)
        if obj.image:
            verify_workout_image.delay(obj.image.url, obj.activity, "cardio", obj.id, obj.user.id)
        return JsonResponse({
            "success": True,
            "cardio": {
                "id": obj.id,
                "user": {
                    "id": obj.user_id,
                    "username": obj.user.username,
                },
                "activity": obj.activity,
                "duration": obj.duration,
                "date": obj.date.isoformat(),
                "comment_count": obj.comment_count,
                "score":score,
                "image_url": obj.image.url if obj.image else None,
            },
            "message": "Cardio workout added successfully"
        }, status=201)
    
                                   
    return JsonResponse(
        {"success": False, "errors": form.errors},
        status=400
    )


@csrf_exempt
def add_sport(request):
    if request.method != "POST":
        return JsonResponse ({ "success": False, "error": "Only Post Allowed"}, status = 405)

    #getting user from JWT Token
    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"success": False, "error": "Authentication required"}, status=401)
    
    body = request.POST
    form = SportForm(body)

    if form.is_valid():
        obj = form.save(commit=False)
        obj.user = user

        if 'image' in request.FILES:
            obj.image = request.FILES['image']

        workout_type = "sport"
        sport = obj.sport
        duration = obj.duration

        score = points(workout_type, sport, duration)
        obj.score = score
        # The workout and its points are saved together or not at all.
        with transaction.atomic():
            obj.save()
            add_points(user, score)

        if obj.image:
            verify_workout_image.delay(obj.image.url, obj.sport, "sport", obj.id, obj.user.id)

        return JsonResponse({
            "success": True,
            "sport": {
                "id": obj.id,
                "user": {
                    "id": obj.user_id,
                    "username": obj.user.username,
                },
                "sport": sport,
                "duration": duration,
                "level": obj.level,
                "date": obj.date.isoformat(),
                "comment_count": obj.comment_count,
                "score":score,
                "image_url": obj.image.url if obj.image else None,
            },
            "message": "Sport workout added successfully"
        }, status=201)
    
    return JsonResponse(
        {"success": False, "errors": form.errors},
        status=400
    )


@csrf_exempt
def add_booze(request):
    if request.method != "POST":
        return JsonResponse ({ "success": False, "error": "Only Post Allowed"}, status = 405)

    #getting user from JWT Token
    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"success": False, "error": "Authentication required"}, status=401)
    
    body = request.POST
    form = BoozeForm(body)

    if form.is_valid():
        obj = form.save(commit=False)
        obj.user = user

        if 'image' in request.FILES:
            obj.image = request.FILES['image']

        workout_type = "booze"
        activity = obj.drinks
        duration = obj.number_of_drinks

        score = points(workout_type, activity, duration)
        obj.score = score
        # The workout and its points are saved together or not at all.
        # No image verification: there's no exercise for a booze photo to be evidence of.
        with transaction.atomic():
            obj.save()
            add_points(user, score)

        return JsonResponse({
            "success": True,
            "booze": {
                "id": obj.id,
                "user": {
                    "id": obj.user_id,
                    "username": obj.user.username,
                },
                "number_of_drinks": obj.number_of_drinks,
                "drinks": obj.drinks,
                "date": obj.date.isoformat(),
                "comment_count": obj.comment_count,
                "score":score,
                "image_url": obj.image.url if obj.image else None,
            },
            "message": "Booze workout added successfully"
        }, status=201)
    
    return JsonResponse(
        {"success": False, "errors": form.errors},
        status=400
    )


def set_json(gym_set):
    return {"reps": gym_set.reps, "weight": float(gym_set.weight)}


def gym_tab_api(request):
    """Everything the Gym tab needs, in one request.

    'exercises' is every exercise the user can pick (the built-in ones and their own), each with
    the sets from the last time they did it. 'recent' is their History: the 20 newest workouts
    that have sets, newest first.
    Each query below runs once, however much the user has logged.
    """
    if request.method != "GET":
        return JsonResponse({"success": False, "error": "Only GET allowed"}, status=405)

    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"success": False, "error": "Authentication required"}, status=401)

    # Every exercise, with the user's latest workout that included it
    last_gym = (
        GymSet.objects.filter(exercise=OuterRef("pk"), gym__user=user)
        .order_by("-gym__date", "-gym_id")
        .values("gym_id")[:1]
    )
    exercises = list(
        Exercise.objects.filter(Q(user=None) | Q(user=user))
        .annotate(last_gym=Subquery(last_gym))
        .order_by("name")
    )

    # The sets of all those workouts at once, grouped by workout and exercise
    last_sets = {}
    for gym_set in GymSet.objects.filter(gym__in={e.last_gym for e in exercises if e.last_gym}):
        last_sets.setdefault((gym_set.gym_id, gym_set.exercise_id), []).append(set_json(gym_set))

    # The 20 newest workouts that have sets
    workouts = (
        Gym.objects.filter(user=user, sets__isnull=False)
        .distinct()
        .order_by("-date")
        .prefetch_related("sets__exercise")[:20]
    )

    return JsonResponse({
        "exercises": [
            {"name": e.name, "last_sets": last_sets.get((e.last_gym, e.id), [])} for e in exercises
        ],
        "recent": [past_gym_json(gym) for gym in workouts],
    })


def past_gym_json(gym):
    """A past gym workout as the Gym tab's History and the details screen show it."""
    return {"id": gym.id, "name": gym.activity, "date": gym.date.isoformat(), "exercises": exercises_json(gym)}


def past_gym_api(request, workout_id):
    """One of the user's gym workouts, however old."""
    if request.method != "GET":
        return JsonResponse({"error": "Only GET allowed"}, status=405)

    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"error": "Authentication required"}, status=401)

    # Another user's workout is answered the same way as one that doesn't exist.
    gym = Gym.objects.filter(id=workout_id, user=user).prefetch_related("sets__exercise").first()
    if gym is None:
        return JsonResponse({"error": "Workout not found"}, status=404)
    return JsonResponse({"workout": past_gym_json(gym)})


def exercises_json(gym):
    """A workout's sets grouped into its exercises, in the order they were done."""
    exercises = {}
    # .all() reads the prefetched sets. A .filter() or .order_by() here would query again per workout.
    for gym_set in gym.sets.all():
        exercise = exercises.setdefault(gym_set.exercise_order, {"name": gym_set.exercise.name, "sets": []})
        exercise["sets"].append(set_json(gym_set))
    return list(exercises.values())


MAX_WORKOUT_TEXT_LENGTH = 2000
MAX_RECORDING_BYTES = 5 * 1024 * 1024  # a minute of phone audio is about 1 MB
MAX_PARSES_PER_DAY = 30


def count_parse(user):
    """Count one more parse for the user today, and return the total."""
    # Django's default in-memory cache is enough while gunicorn runs a single worker. The counts
    # reset on deploy, which is fine for a spending cap.
    key = f"parse-workout:{user.id}:{timezone.now().date()}"
    cache.add(key, 0, timeout=24 * 60 * 60)
    return cache.incr(key)


@csrf_exempt
def parse_workout_api(request):
    """Turn a recording ('audio') or a description ('text') into add-workout fields. Saves nothing."""
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Only Post Allowed"}, status=405)

    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"success": False, "error": "Authentication required"}, status=401)

    audio = request.FILES.get("audio")
    text = request.POST.get("text", "").strip()

    if audio is None and not text:
        return JsonResponse({"success": False, "error": "Send either 'text' or 'audio'"}, status=400)
    if audio is not None and not (audio.content_type or "").startswith("audio/"):
        return JsonResponse({"success": False, "error": "'audio' must be an audio file"}, status=400)
    if audio is not None and audio.size > MAX_RECORDING_BYTES:
        return JsonResponse({"success": False, "error": "That recording is too long. Keep it under a minute."}, status=413)
    if count_parse(user) > MAX_PARSES_PER_DAY:
        return JsonResponse({"success": False, "error": "You've reached today's limit. You can still add workouts by hand."}, status=429)

    # Once there's a transcript, every response includes it, so a failure never costs the user their words.
    try:
        if audio is not None:
            text = transcribe(audio)
            if not text:
                return JsonResponse({"success": False, "error": "We couldn't hear anything in that recording."}, status=422)
        if len(text) > MAX_WORKOUT_TEXT_LENGTH:
            return JsonResponse({"success": False, "error": "That description is too long.", "transcript": text}, status=413)
        workout = parse_workout(text)
    except VoiceServiceError as e:
        print(f"Voice logging failed for user {user.id}: {e}")
        return JsonResponse({"success": False, "error": "Something went wrong on our end. Please try again.", "transcript": text}, status=502)

    if workout is None:
        return JsonResponse({"success": False, "error": "We couldn't find a workout in that.", "transcript": text}, status=422)

    return JsonResponse({"success": True, "transcript": text, "workout": workout})


@csrf_exempt
def add_comment_api_jwt(request):

    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Only Post Allowed"}, status=405)
    
    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"success": False, "error": "Authentication required"}, status=401)
    
    try:
        data=json.loads(request.body)
        workout_id = data.get('workout_id')
        workout_type = data.get('workout_type')
        comment_text = data.get('text')
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "Invalid JSON"}, status = 400)
        
    if not all([workout_id, workout_type, comment_text]):
        return JsonResponse({"success": False, "error": "Missing required fields"}, status = 400)


    if workout_type == 'cardio':
        model = Cardio
    elif workout_type == 'gym':
        model = Gym
    elif workout_type == 'sport':
        model = Sport
    elif workout_type == 'booze':
        model = Booze
    else:
        return JsonResponse({"success": False, "error": "Invalid workout type"}, status = 400)

    try: 

        if len(comment_text) > 200:
            return JsonResponse({"success": False, "error": "Comment too long"}, status=400)
        
        workout = get_object_or_404(model, pk=workout_id)
        ct = ContentType.objects.get_for_model(workout)
        comment = Comment.objects.create(
            user=user,
            text=comment_text,
            content_type=ct,
            object_id=workout_id,
        )

        # Fire-and-forget: email the workout owner (weekly-throttled). Never let a broker
        # hiccup break comment creation.
        try:
            send_comment_notification.delay(comment.id)
        except Exception as e:
            print(f"Failed to enqueue comment notification: {e}")

        return JsonResponse({
            "success": True,
            "comment": {
                "id": comment.id,
                "user": {
                    "username": comment.user.username,
                },
                "text": comment.text,
                "created_at": comment.created_at.isoformat(),
            },
            "message": "Comment added successfully"
        }, status=201)
    
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status = 500)
    

LIKEABLE_WORKOUTS = {'cardio': Cardio, 'gym': Gym, 'sport': Sport, 'booze': Booze}


@csrf_exempt
def toggle_like_api_jwt(request):
    """Like the workout if the user hasn't yet, otherwise unlike it."""
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Only Post Allowed"}, status=405)

    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"success": False, "error": "Authentication required"}, status=401)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "Invalid JSON"}, status=400)

    model = LIKEABLE_WORKOUTS.get(data.get('workout_type'))
    if model is None:
        return JsonResponse({"success": False, "error": "Invalid workout type"}, status=400)

    workout = get_object_or_404(model, pk=data.get('workout_id'))
    like, created = Like.objects.get_or_create(
        user=user,
        content_type=ContentType.objects.get_for_model(model),
        object_id=workout.id,
    )
    if not created:
        like.delete()

    return JsonResponse({"success": True, "liked": created, "like_count": workout.likes.count()})


def get_comments_api(request, workout_type, workout_id):
    if workout_type == 'cardio':
        model = Cardio
    elif workout_type == 'gym':
        model = Gym
    elif workout_type == 'sport':
        model = Sport
    elif workout_type == 'booze':
        model = Booze
    else:
        return JsonResponse({"success": False, "error": "Invalid workout type"}, status=400)

    try:
        workout = get_object_or_404(model, pk=workout_id)
        ct = ContentType.objects.get_for_model(workout)
        
        comments = Comment.objects.filter(
            content_type=ct,
            object_id=workout.id
        ).select_related('user').order_by('-created_at')
        
        comments_data = [{
            "id": comment.id,
            "user": {
                "username": comment.user.username
            },
            "text": comment.text,
            "created_at": comment.created_at.isoformat()
        } for comment in comments]
        
        return JsonResponse({
            "success": True, 
            "comments": comments_data
        })
    
    except Exception as e:
        return JsonResponse({
            "success": False, 
            "error": str(e)
        }, status=500)
    
    
@csrf_exempt
def add_image(request, workout_id):
    if request.method != 'POST':
        return JsonResponse({"error": "Only POST requests allowed"}, status = 405)
    
    try:
        user = get_user_from_token(request)
        if not user:
            return JsonResponse({"Error": "Authentication failed"}, status = 401)
        

        workout_type = request.POST.get('workout_type')
        model = VERIFIABLE_WORKOUTS.get(workout_type)
        # Only the owner's workouts: someone else's looks the same as one that doesn't exist.
        workout = model.objects.filter(id=workout_id, user=user).first() if model else None
        if workout is None:
            return JsonResponse({"error": "Workout not found"}, status = 404)

        if 'image' in request.FILES:
            # Remember the photo being replaced: once the workout points at the new one,
            # nothing else knows the old one is still on Cloudinary.
            old_photo_id = workout.image.public_id if workout.image else None
            workout.image = request.FILES['image']
            #must save to db so cloudinary processes before extracting url
            workout.save()
            exercise = workout.sport if isinstance(workout, Sport) else workout.activity
            try:
                if old_photo_id and old_photo_id != workout.image.public_id:
                    delete_cloudinary_photos.delay([old_photo_id])
                verify_workout_image.delay(workout.image.url, exercise, workout_type, workout.id, workout.user.id)
            except Exception as e:
                return JsonResponse({"error": str(e)}, status = 500)

        else:
            return JsonResponse({"error": "Image not found"}, status = 404)
        
        workout.save()

        return JsonResponse({"success": True, "Message": "Image added to workout successfully", "image_url": workout.image.url if workout.image else None}, status = 201)
    
    except Exception as e:
        return JsonResponse({"error": str(e)}, status = 500)
    

WORKOUT_MODELS ={
    'cardio': Cardio,
    'gym': Gym,
    'sport': Sport,
}

@csrf_exempt
def update_date(request, workout_id, workout_type):
    if request.method != 'PATCH':
        return JsonResponse({"error": "Only PATCH requests allowed"}, status = 405)
    
    try:
        user = get_user_from_token(request)
        if not user:
            return JsonResponse({"Error": "Authentication failed"}, status = 401)
        
        model = WORKOUT_MODELS.get(workout_type, None)
        if not model:
            return JsonResponse({"Error": f"Invalid workout type: {workout_type}"}, status=404)
        try:
            workout = model.objects.get(id=workout_id, user=user)
        except model.DoesNotExist:
            return JsonResponse({"Error": "Workout not found"}, status=404)
        
        
        try:
            new_date = parse_datetime(json.loads(request.body)["date"])
        except (ValueError, KeyError, TypeError):
            new_date = None
        if new_date is None:
            return JsonResponse({"error": "Body must include an ISO datetime in 'date'"}, status=400)
        if timezone.is_naive(new_date):
            new_date = timezone.make_aware(new_date)

        workout.date = new_date
        workout.save(update_fields=["date"])
        return JsonResponse({"message": "Date updated", "date": workout.date.isoformat()})
    
    except Exception as e:
        return JsonResponse({"Error": str(e)}, status=500)


@csrf_exempt
def update_gym(request, workout_id):
    """Replace a gym workout's name and exercises.

    The score, date, photo and started_at stay as they are, and no points are added: the
    workout earned its points when it was logged.
    """
    if request.method != 'PATCH':
        return JsonResponse({"error": "Only PATCH requests allowed"}, status=405)

    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"Error": "Authentication failed"}, status=401)

    # Another user's workout is answered the same way as one that doesn't exist.
    try:
        gym = Gym.objects.get(id=workout_id, user=user)
    except Gym.DoesNotExist:
        return JsonResponse({"Error": "Workout not found"}, status=404)

    try:
        body = json.loads(request.body)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JsonResponse({"error": "Body must be a JSON object"}, status=400)

    activity = body.get("activity")
    exercises = body.get("exercises")
    if not isinstance(activity, str) or not 1 <= len(activity.strip()) <= 75:
        problem = "Enter a workout name of 75 characters or fewer"
    elif exercises == []:
        problem = "Keep at least one exercise"
    else:
        problem = exercise_problem(exercises)
    if problem:
        return JsonResponse({"error": problem}, status=400)

    # The name, the JSON copy and the set rows change together or not at all.
    with transaction.atomic():
        gym.activity = activity.strip()
        gym.exercises = exercises
        gym.save(update_fields=["activity", "exercises"])
        gym.sets.all().delete()
        save_sets(gym, exercises)

    return JsonResponse({"success": True, "gym": gym_json(gym)})
