from django.http import JsonResponse
from django.shortcuts import render, redirect

from profile_page.models import Profile

from .models import Users
from django.contrib.auth.forms import UserCreationForm, AuthenticationForm
from django.contrib.auth import login, logout
from django.views.decorators.csrf import csrf_exempt
import json
from django.contrib.auth.models import User

from django.http import JsonResponse
from django.middleware.csrf import get_token

from rest_framework_simplejwt.tokens import RefreshToken, AccessToken
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.views import TokenRefreshView

import logging
from django.core.cache import cache
from django.db import transaction
from fitness.models import Booze, Cardio, Gym, Sport
from groups.models import FitnessGroup
from wearables.models import WearableConnection
# Borrowed rather than copied a sixth time; the copies are due to become one shared helper.
from profile_page.views import get_user_from_token
from .tasks import delete_cloudinary_photos, revoke_wearable_access

logger = logging.getLogger(__name__)


# Create your views here.

def users_list(request):
    users = Users.objects.all().order_by('-date')
    return render(request, 'users/users_list.html', {'users': users})


#####JSON_Version#####
def users_list_api(request):
    user_list = Users.objects.all().order_by('-date')
    data = [
        {
            "id": u.id,
            "title": u.title,
            "slug": u.slug,
            "body": u.body,
            "date": u.date.isoformat() if u.date else None,
        }
        for u in user_list
    ]
    return JsonResponse({"users": data})


def register(request):
    if request.method == "POST":
        form = UserCreationForm(request.POST)
        if form.is_valid():
            login(request, form.save()) #form.save also returns a user value, like get_user
            return redirect("posts:list")
    else:
        form = UserCreationForm()
    return render(request, 'users/users_register.html', { "form" : form})


#####JSON_Version#####

def register_api_not_usingJSON(request):
    if request.method == "POST":
        form = UserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
        

            return JsonResponse({ "success" : True, "user": {
                "id": user.id,
                "username": user.username,
                },

            "message": "User registered successfully"},
            status = 201
            )
    
        return JsonResponse(
            {"success": False, "errors": form.errors},
            status = 400
        )
    return JsonResponse({
        "success": False,
        "message": "Only POST method allowed",
    },
    status=405
    )

    ### JWT Authentication Version
@csrf_exempt
def register_api_jwt(request):
            if request.method == "POST":
                try:
                    data = json.loads(request.body)
                    username = data.get("username")
                    password = data.get("password")
                    email = data.get("email", "")

                    if not username or not password:
                        return JsonResponse({"success": False, "error": "Missing Fields"})
                    
                    if User.objects.filter(username=username).exists():
                        return JsonResponse({"success": False, "error": "Username already exists"})

                    user = User.objects.create_user(username=username, password=password, email = email)
                    Profile.objects.create(user=user)

                    refresh = RefreshToken.for_user(user)

                    return JsonResponse({
                        "success": True,
                        "user": {"id": user.id, "username": user.username},
                        "access": str(refresh.access_token),
                        "refresh": str(refresh),
                        "message": "User Registered Successfully"
                    }, status = 201)
                
                except Exception as e:
                    return JsonResponse({"success": False, "message": "Only Post Allowed"}, status = 405)




def login_view(request):
    if request.method == "POST":
        form = AuthenticationForm(data = request.POST)
        if form.is_valid():
            login(request, form.get_user()) #login uses a request and user value
            if 'next' in request.POST:
                return redirect(request.POST.get('next'))
            else:
                return redirect("posts:list")
    else:
        form = AuthenticationForm()
    return render(request, 'users/login.html', { "form" : form})

#####JSON_Version#####

def login_view_api(request):
    # Handle CORS preflight requests
    if request.method == 'OPTIONS':
        response = JsonResponse({})
        return response
    
    if request.method == "POST":
        try:
            if not request.body:
                response = JsonResponse({"success": False, "error": "Empty request body"}, status=400)
                return response
            
            data = json.loads(request.body)
            username = data.get("username")
            password = data.get("password")
            
            if not username or not password:
                response = JsonResponse({"success": False, "error": "Missing username or password"}, status=400)
                return response
            
            # Authenticate user
            from django.contrib.auth import authenticate
            user = authenticate(request, username=username, password=password)
            
            if user is not None:
                login(request, user)
                response = JsonResponse({
                    "success": True,
                    "user": {
                        "id": user.id,
                        "username": user.username,
                    },
                    "message": "User logged-in successfully"
                }, status=200)
                return response
            else:
                response = JsonResponse({"success": False, "error": "Invalid username or password"}, status=400)
                return response
        except json.JSONDecodeError:
            response = JsonResponse({"success": False, "error": "Invalid JSON"}, status=400)
            return response
        except Exception as e:
            response = JsonResponse({"success": False, "error": str(e)}, status=500)
            return response
    
    response = JsonResponse({
        "success": False,
        "message": "Only POST method allowed",
    }, status=405)
    return response


#### JWT Authentication verion
@csrf_exempt
def login_view_api_jwt(request):

    # Handle CORS preflight requests
    if request.method == 'OPTIONS':
        response = JsonResponse({})
        return response
    
    if request.method == "POST":
        try:
            if not request.body:
                response = JsonResponse({"success": False, "error": "Empty request body"}, status=400)
                return response
            
            data = json.loads(request.body)
            username = data.get("username")
            password = data.get("password")
            
            if not username or not password:
                response = JsonResponse({"success": False, "error": "Missing username or password"}, status=400)
                return response
            
            # Authenticate user
            from django.contrib.auth import authenticate
            user = authenticate(request, username=username, password=password)
            
            
            
            if user is not None:

                refresh = RefreshToken.for_user(user)

                response = JsonResponse({
                    "success": True,
                    "user": {
                        "id": user.id,
                        "username": user.username,
                    },
                    "access": str(refresh.access_token),
                    "refresh": str(refresh),
                    "message": "User logged-in successfully",
                }, status=200)
                return response
            else:
                response = JsonResponse({"success": False, "error": "Invalid username or password"}, status=400)
                return response
        except json.JSONDecodeError:
            response = JsonResponse({"success": False, "error": "Invalid JSON"}, status=400)
            return response
        except Exception as e:
            response = JsonResponse({"success": False, "error": str(e)}, status=500)
            return response
    
    response = JsonResponse({
        "success": False,
        "message": "Only POST method allowed",
    }, status=405)

    
    return response



@csrf_exempt
def register_api(request):
    # Handle CORS preflight requests
    if request.method == 'OPTIONS':
        response = JsonResponse({})
        return response
    
    if request.method == "POST":
        try:
            if not request.body:
                response = JsonResponse({"success": False, "error": "Empty request body"}, status=400)
                return response
            
            data = json.loads(request.body)
        except json.JSONDecodeError:
            response = JsonResponse({"success": False, "error": "Invalid JSON"}, status=400)
            return response
        
        username = data.get("username")
        password = data.get("password")
        email = data.get("email", "")

        if not username or not password:
            response = JsonResponse({"success": False, "error": "Missing fields"}, status=400)
            return response

        if User.objects.filter(username=username).exists():
            response = JsonResponse({"success": False, "error": "Username already taken"}, status=400)
            return response

        try:
            user = User.objects.create_user(username=username, password=password, email=email)
            login(request, user)
            Profile.objects.create(user=user)
            response = JsonResponse({
                "success": True,
                "user": {"id": user.id, "username": user.username},
                "message": "User registered successfully"
            }, status=201)
            return response
        except Exception as e:
            response = JsonResponse({"success": False, "error": str(e)}, status=500)
            return response

    response = JsonResponse({"success": False, "message": "Only POST allowed"}, status=405)
    return response


@csrf_exempt
def check_auth_api(request):
    """Check if user is authenticated"""
    if request.method == 'OPTIONS':
        response = JsonResponse({})
        return response
    
    if request.method == 'GET':
        if request.user.is_authenticated:
            response = JsonResponse({
                "authenticated": True,
                "user": {
                    "id": request.user.id,
                    "username": request.user.username,
                }
            })
        else:
            response = JsonResponse({
                "authenticated": False,
                "user": None
            })
        return response
    
    response = JsonResponse({"success": False, "message": "Only GET allowed"}, status=405)
    return response


#### Check_auth JWT Authentication Version
@csrf_exempt
def check_auth_api_jwt(request):
    """Check if user is authenticated"""
    if request.method == 'OPTIONS':
        response = JsonResponse({})
        return response
    
    if request.method == 'GET':

        auth_header = request.headers.get('Authorization', '')
            
        if not auth_header.startswith('Bearer '):
            return JsonResponse({
                "authenticated": False,
                "user": None
            })
        token = auth_header.split(' ')[1]

        try:

            access_token = AccessToken(token)
            user_id = access_token['user_id']

            try: 
                user = User.objects.get(id = user_id)
                return JsonResponse({
                    "authenticated": True,
                    "user": {
                        "id": user.id,
                        "username": user.username,
                    }
                })
            
            except User.DoesNotExist:
                return JsonResponse({
                    "authenticated": False,
                    "user": None
                })
        except (InvalidToken, TokenError):
                #Token is Invalid/Expired
                return JsonResponse({
                    "authenticated": False,
                    "user": None
                })

    return JsonResponse({"success": False, "message": "Only GET Allowed"}, status = 405)


def logout_view(request):
    if request.method == "POST":
        logout(request)
        return redirect("posts:list")
    


#####JSON_Version#####

@csrf_exempt
def logout_view_api(request):
    # Handle CORS preflight requests
    if request.method == 'OPTIONS':
        response = JsonResponse({})
        return response
    
    if request.method == "POST":
        logout(request)
        response = JsonResponse({
            "success": True,
            "message": "User logged out successfully"
        }, status=200)
        return response

    response = JsonResponse({
        "success": False,
        "message": "Only POST method allowed"
    }, status=405)
    return response


def csrf(request):
    return JsonResponse({"csrfToken": get_token(request)})


##### Account deletion (JWT) #####

MAX_WRONG_PASSWORDS = 5            # wrong passwords allowed before answering 429
WRONG_PASSWORD_WINDOW = 15 * 60    # seconds until the count starts again


def hand_over_groups(user):
    """Give each group the user owns to its longest-standing other member.

    FitnessGroup.owner cascades, so without this, deleting the user would delete the group
    for every member. A group with nobody else in it is left to that cascade.
    """
    membership = FitnessGroup.members.through
    for group in user.owned_groups.all():
        # Memberships have no join date, but their IDs grow in the order people joined.
        oldest = membership.objects.filter(fitnessgroup=group).exclude(user=user).order_by("id").first()
        if oldest:
            group.owner = oldest.user
            group.save(update_fields=["owner"])


def workout_photo_ids(user):
    """Cloudinary IDs of every photo on the user's workouts."""
    ids = []
    for model in (Gym, Cardio, Sport, Booze):
        ids += [workout.image.public_id for workout in model.objects.filter(user=user) if workout.image]
    return ids


def start_cleanup(photo_ids, wearable_tokens):
    """Queue the clean-up that happens outside our database, after the user is gone."""
    try:
        if photo_ids:
            delete_cloudinary_photos.delay(photo_ids)
        for device_type, access_token, refresh_token in wearable_tokens:
            revoke_wearable_access.delay(device_type, access_token, refresh_token)
    except Exception:
        # The account is already deleted, so a broker problem must not turn this into an
        # error. Log the IDs so the photos can still be removed by hand.
        logger.exception("Account deleted, but its clean-up could not be queued. Photos: %s", photo_ids)


@csrf_exempt
def delete_account_api_jwt(request):
    """Permanently delete the logged-in user's account. Body: {"password": "..."}.

    200 deleted, 400 wrong password (not 401, which the apps treat as an expired login),
    401 not logged in, 429 too many wrong passwords.
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Only POST allowed"}, status=405)

    user = get_user_from_token(request)
    if not user:
        return JsonResponse({"success": False, "error": "Authentication required"}, status=401)

    try:
        password = json.loads(request.body).get("password")
    except (json.JSONDecodeError, AttributeError):
        return JsonResponse({"success": False, "error": "Invalid JSON"}, status=400)

    # Wrong passwords are counted so a stolen login token can't be used to guess the password.
    # Django's default in-memory cache is enough while gunicorn runs a single worker.
    attempts_key = f"delete-account-wrong:{user.id}"
    if cache.get(attempts_key, 0) >= MAX_WRONG_PASSWORDS:
        return JsonResponse(
            {"success": False, "error": "Too many wrong attempts. Try again in a few minutes."}, status=429
        )
    if not user.check_password(password):
        cache.add(attempts_key, 0, timeout=WRONG_PASSWORD_WINDOW)
        cache.incr(attempts_key)
        return JsonResponse({"success": False, "error": "Incorrect password"}, status=400)

    # Read these first: the rows that hold them are deleted along with the user.
    photo_ids = workout_photo_ids(user)
    wearable_tokens = list(
        WearableConnection.objects.filter(user=user).values_list("device_type", "access_token", "refresh_token")
    )

    with transaction.atomic():
        hand_over_groups(user)
        # simplejwt keeps a deleted user's refresh tokens (with user set to NULL) unless told otherwise.
        OutstandingToken.objects.filter(user=user).delete()
        # Cascades to the profile, workouts (with the comments and likes on them), the user's
        # own comments and likes, scores, insights and wearable connections.
        user.delete()
        # Outside clean-up starts only once the deletion has really been committed.
        transaction.on_commit(lambda: start_cleanup(photo_ids, wearable_tokens))

    cache.delete(attempts_key)
    return JsonResponse({"success": True, "message": "Account deleted"})


class TokenRefreshOr401View(TokenRefreshView):
    """Token refresh that answers 401 when the token's user has been deleted.

    simplejwt looks the user up with .get(), so a deleted account's refresh token raised
    User.DoesNotExist and came back as a 500. A 401 is what logs the user's other devices out.
    """

    def post(self, request, *args, **kwargs):
        try:
            return super().post(request, *args, **kwargs)
        except User.DoesNotExist:
            raise InvalidToken("This account no longer exists")


#def register_view(request):
   # register = Users.objects.get

    #return render(request,'users/register_view.html', {'users' : user})
     
     
#def login_view(request):

   # return

#def logout_view(request):
    #return
     
#def profile_view(request):

 #   return
     

