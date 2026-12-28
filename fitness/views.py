from django.utils import timezone
from django.utils.dateparse import parse_datetime
import json
from django.http import JsonResponse
from django.shortcuts import render, redirect
from .models import Booze, Cardio, Gym, Comment, Like, Sport, Workout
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
    exercises = json.loads(body.get('exercises', '[]'))

    form = GymForm(body)

    if form.is_valid():
        obj = form.save(commit=False)
        obj.user = user

        if 'image' in request.FILES:
            obj.image = request.FILES['image']

        workout_type = "gym"
        activity = obj.activity
        duration = 0

        score = points(workout_type, activity, duration)
        user.profile.score += score
        user.profile.save()

        #add score and exercises to workout object
        obj.score = score
        obj.exercises = exercises
        obj.save()

        if obj.image:
            verify_workout_image.delay(obj.image.url, obj.activity, "gym", obj.id, obj.user.id)

        return JsonResponse({
            "success": True,
            "gym": {
                "id": obj.id,
                "user": {
                    "id" : obj.user_id,
                    "username": obj.user.username,
                },
                "activity": obj.activity,
                "date": obj.date.isoformat(),
                "comment_count": obj.comment_count,
                "score": score,
                "exercises": exercises,
                "image_url": obj.image.url if obj.image else None,
            },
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
        user.profile.score += score
        user.profile.save()

        obj.score = score
        obj.save()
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
        user.profile.score += score
        user.profile.save()

        obj.score = score
        obj.save()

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
        user.profile.score += score
        user.profile.save()

        # No image verification: there's no exercise for a booze photo to be evidence of.
        obj.score = score
        obj.save()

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


        
        

