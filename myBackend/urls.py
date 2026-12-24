"""
URL configuration for myBackend project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from . import views
from django.conf.urls.static import static
from django.conf import settings
from rest_framework_simplejwt.views import TokenObtainPairView
from users.views import TokenRefreshOr401View

urlpatterns = [
   #path('admin/', admin.site.urls),
    #path('', views.homepage, name='home'),  # Add this for root URL to fix 404
   # path('api/', views.homepage, name='home_api'),  # Keep this for backward compatibility
   # path('leaderboard/', views.leaderboard, name='leaderboard'),  # Uncomment this
   # path('about/', views.about, name='about'),  # Regular page route
   # path('api/about/', views.about, name='about_api'),  # Keep API route if needed
   # path('posts/', include('posts.urls')),  # Regular page routes
    #path('api/posts/', include('posts.urls')),  # Keep API routes
   # path('users/', include('users.urls')),  # Changed from 'api/users/' to match frontend
   # path('api/users/', include('users.urls')),  # Keep API route for consistency
    # Remove line 30: path('api/register',include ('users.urls')),  # This is wrong/duplicate
   # path('fitness/', include('fitness.urls')),  # Regular page routes
   # path('api/fitness/', include('fitness.urls')),  # Keep API routes
    #path('profile/', include('profile_page.urls')),  # Regular page routes
   # path('api/profile/', include('profile_page.urls')),  # Keep API routes
  #  path('api/leaderboard/', views.leaderboard_api, name='leaderboard_api'),  # API endpoint

    path('admin/', admin.site.urls),
    path('', views.homepage, name='home'),
    path('leaderboard/', views.leaderboard, name='leaderboard'),
    path('about/', views.about, name='about'),
    
    # API routes only - remove duplicates
    path('api/leaderboard/', views.leaderboard_api, name='leaderboard_api'),
    path('api/leaderboard/history/', views.leaderboard_history_weeks_api_jwt, name='leaderboard_history_weeks'),
    path('api/leaderboard/history/<str:week_start>/', views.leaderboard_history_api_jwt, name='leaderboard_history'),
    path('api/posts/', include('posts.urls')),
    path('users/', include('users.urls')),  # This already has /api/ paths inside
    path('api/fitness/', include('fitness.urls')),  # This already has /api/ paths inside
    path('api/profile/', include('profile_page.urls')),
    path('groups/', include('groups.urls')),

    #JWT Authentication Routes
    path('api/token/', TokenObtainPairView.as_view(), name='token_obtain_pair'),
    # Our subclass answers 401 (not 500) for a deleted user's token
    path('api/token/refresh/', TokenRefreshOr401View.as_view(), name='token_refresh'),

    #wearables
    path('api/wearables/', include('wearables.urls')),

    #AI weekly insights
    path('api/insights/', include('insights.urls')),

    #email notification unsubscribe (public, token-based)
    path('notifications/', include('notifications.urls')),

]

urlpatterns += static(settings.MEDIA_URL, document_root = settings.MEDIA_ROOT)