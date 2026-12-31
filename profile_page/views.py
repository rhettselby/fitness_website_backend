from collections import Counter
from datetime import date
import json
from django.http import JsonResponse
from django.shortcuts import render, redirect
from fitness.models import Booze, Cardio, Gym, GymSet, Sport
from groups.models import WeeklyScore
from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import csrf_exempt
from . import forms
from .models import Profile
from rest_framework_simplejwt.tokens import AccessToken
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from django.contrib.auth.models import User

def get_user_from_token(request):
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None

    token = auth_header.split(" ")[1]
    try:
        access_token = AccessToken(token)
        user_id = access_token["user_id"]
        return User.objects.get(id=user_id)
    except (InvalidToken, TokenError, User.DoesNotExist):
        return None


# Create your views here.

@login_required(login_url="/users/login/")
def viewpage(request):
    user = request.user
    cardio = Cardio.objects.filter(user = user).order_by('-date')
    gym = Gym.objects.filter(user = user).order_by('-date')
    workout_list = []
    workout_list.extend(cardio) #extend adds items form query to list, .append would add the entire query
    workout_list.extend(gym)
    workout_list = sorted(workout_list, key=lambda w: w.date, reverse=True)
    return render(request, 'profile_page/profile.html', { "workouts" : workout_list, "user" : user})

#####JSON_Version#####
@csrf_exempt
@login_required(login_url="/users/login/")
def viewpage_api(request):
    # Handle CORS preflight requests
    if request.method == 'OPTIONS':
        response = JsonResponse({})
        return response
    
    if not request.user.is_authenticated:
        response = JsonResponse({"error": "Authentication required"}, status=401)
        return response
    
    user = request.user
    cardio = Cardio.objects.filter(user = user).order_by('-date')
    gym = Gym.objects.filter(user = user).order_by('-date')
    workout_list = []
    workout_list.extend(cardio) #extend adds items form query to list, .append would add the entire query
    workout_list.extend(gym)
    workout_list = sorted(workout_list, key=lambda w: w.date, reverse=True)

    workouts = []
    for w in workout_list:
        workouts.append({
            "id": w.id,
            "type": "cardio" if isinstance(w, Cardio) else "gym",
            "activity": w.activity,
            "date": w.date.isoformat(),
            "duration": w.duration if isinstance(w, Cardio) else None,
        })

    # Get user profile info
    try:
        profile = Profile.objects.get(user=user)
        profile_data = {
            "bio": profile.bio if profile.bio else None,
            "location": profile.location if profile.location else None,
            "birthday": profile.birthday if profile.birthday else None,
        }
    except Profile.DoesNotExist:
        profile_data = {
            "bio": None,
            "location": None,
            "birthday": None,
        }

    response = JsonResponse({
        "workouts": workouts,
        "user": {
            "id": user.id,
            "username": user.username,
        },
        "profile": profile_data
    })
    return response


def get_activity_name(w):
    if isinstance(w, Sport):
        return w.sport
    elif isinstance(w, Booze):
        return f"{w.number_of_drinks} drinks"
    else:
        return w.activity


def get_workout_type(w):
    if isinstance(w, Cardio):
        return "cardio"
    elif isinstance(w, Sport):
        return "sport"
    elif isinstance(w, Gym):
        return "gym"
    elif isinstance(w, Booze):
        return "booze"
    else:
        return "unknown"


def personal_records(user):
    """The heaviest set of the user's 5 most logged exercises. Bodyweight exercises go by reps."""
    best, times_logged = {}, Counter()
    sets = GymSet.objects.filter(gym__user=user).order_by("-weight", "-reps")
    for name, reps, weight in sets.values_list("exercise__name", "reps", "weight"):
        times_logged[name] += 1
        best.setdefault(name, {"name": name, "reps": reps, "weight": float(weight)})
    return [best[name] for name, _ in times_logged.most_common(5)]


def trophies(user):
    """How many finished weeks the user won, and their best finish (None before the first one)."""
    mine = dict(WeeklyScore.objects.filter(user=user).values_list("week_start", "score"))
    ranks = dict.fromkeys(mine, 1)
    for week, score in WeeklyScore.objects.filter(week_start__in=mine).values_list("week_start", "score"):
        if score > mine[week]:
            ranks[week] += 1
    finishes = list(ranks.values())
    return {"wins": finishes.count(1), "best_rank": min(finishes, default=None)}


### JWT Authentication

@csrf_exempt
def viewpage_api_jwt(request):
    if request.method == "OPTIONS":
        return JsonResponse({})

    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"error": "Authentication required"}, status=401)

    cardio = Cardio.objects.filter(user=user).order_by("-date")
    gym = Gym.objects.filter(user=user).order_by("-date")
    sport = Sport.objects.filter(user=user).order_by("-date")
    booze = Booze.objects.filter(user=user).order_by("-date")

    workout_list = list(cardio) + list(gym) + list(sport) + list(booze)
    workout_list.sort(key=lambda w: w.date, reverse=True)

    workouts = [
    {
        "id": w.id,
        "type": get_workout_type(w),
        "activity": get_activity_name(w),
        "date": w.date.isoformat(),
        "duration": w.duration if not isinstance(w, Gym) else None,
        "image_url": w.image.url if w.image else None,
    }
    for w in workout_list
]

    try:
        profile = Profile.objects.get(user=user)
        profile_data = {
            "bio": profile.bio,
            "location": profile.location,
            "birthday": profile.birthday.isoformat() if profile.birthday else None,
        }
    except Profile.DoesNotExist:
        profile_data = {
            "bio": None,
            "location": None,
            "birthday": None,
        }

    return JsonResponse({
        "user": {
            "id": user.id,
            "username": user.username,
        },
        "profile": profile_data,
        "workouts": workouts,
        "records": personal_records(user),
        "trophies": trophies(user),
    })


@login_required(login_url = "/users/login/")
def editprofile(request):
    profile, _ = Profile.objects.get_or_create(user=request.user)
    if request.method == "POST":
        form = forms.EditProfile(request.POST, instance = profile)
        if form.is_valid():
            form.save()
            return redirect('profile_page:profile')
    else:
        form = forms.EditProfile(instance = profile)
    return render(request, 'profile_page/edit_profile.html', {'form' : form})

#####JSON_Version#####
@login_required(login_url = "/users/login/")
def editprofile_api(request):
    profile, _ = Profile.objects.get_or_create(user=request.user)
    if request.method == "POST":
        form = forms.EditProfile(request.POST, instance = profile)
        if form.is_valid():
            p = form.save()
            return JsonResponse({"success": True, "profile": {
                "user": {
                    "id": p.user_id,
                    "username": p.user.username,
                },
                "bio": p.bio,
                "birthday": p.birthday.isoformat,
                "location": p.location,
            }
            }, status=200)
            
    else:
        form = forms.EditProfile(instance = profile)
    return JsonResponse({"success": False, "errors": form.errors}, status = 400)

### JWT Authentication Version

@csrf_exempt
def editprofile_api_jwt(request):
    if request.method == "OPTIONS":
        return JsonResponse({})

    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"error": "Authentication required"}, status=401)

    profile, _ = Profile.objects.get_or_create(user=user)

    if request.method == "POST":
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        profile.bio = data.get("bio", "")
        profile.location = data.get("location", "")

        birthday_str = data.get("birthday")
        profile.birthday = date.fromisoformat(birthday_str) if birthday_str else None

        profile.save()
        return JsonResponse({
            "success": True,
            "profile": {
                "bio": profile.bio,
                "location": profile.location,
                "birthday": profile.birthday.isoformat() if profile.birthday else None,
            }
        })

    return JsonResponse({"error": "Only POST allowed"}, status=405)