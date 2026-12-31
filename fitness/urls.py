from django.urls import path
from . import views

app_name = 'fitness'

urlpatterns = [
     #jwt authentication url's
  path('add/gym/', views.add_gym_api_jwt, name="add_gym_jwt"),
  path('add/cardio/', views.add_cardio_api_jwt, name="add_cardio_jwt"),
  path('add/sport/', views.add_sport, name="add_sport"),
  path('add/booze/', views.add_booze, name="add_booze"),
  path('parse-workout/', views.parse_workout_api, name="parse_workout"),
  path('gym-tab/', views.gym_tab_api, name="gym_tab"),
  path("api/gym/<int:workout_id>/", views.past_gym_api, name="past_gym"),
  path("api/comments/<str:workout_type>/<int:workout_id>/", views.get_comments_api, name='get_comments_api'),
  path("api/comments/", views.add_comment_api_jwt, name = 'add_comment_api_jwt'),
  path("api/likes/", views.toggle_like_api_jwt, name = 'toggle_like_api_jwt'),
  path("api/add-image/<int:workout_id>/", views.add_image, name = 'add_image'),
  path("api/update_date/<int:workout_id>/<str:workout_type>/", views.update_date, name='update_date'),
  path("api/update_gym/<int:workout_id>/", views.update_gym, name='update_gym'),
]
