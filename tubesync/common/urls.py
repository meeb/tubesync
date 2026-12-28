from django.conf import settings
from django.urls import path
from django.views.generic.base import RedirectView
from django.http import HttpResponse
from .views import (
    error403,
    error404,
    error500,
    HealthCheckView,
    oidc_callback,
    oidc_login,
    oidc_logout,
    oidc_session,
    toggle_theme,
)


app_name = 'common'
robots_view = HttpResponse(settings.ROBOTS, content_type='text/plain')
favicon_uri = settings.STATIC_URL + 'images/favicon.ico'
favicon_view = RedirectView.as_view(url=favicon_uri, permanent=False)


urlpatterns = [

    path('error403',
        error403,
        name='error403'),

    path('error404',
        error404,
        name='error404'),

    path('error500',
        error500,
        name='error500'),

    path('robots.txt',
        lambda r: robots_view,
        name='robots'),

    path('favicon.ico',
        favicon_view,
        name='favicon'),

    path('healthcheck',
        HealthCheckView.as_view(),
        name='healthcheck'),

    path('oidc/login',
        oidc_login,
        name='oidc-login'),

    path('oidc/callback',
        oidc_callback,
        name='oidc-callback'),

    path('oidc/logout',
        oidc_logout,
        name='oidc-logout'),

    path('oidc/session',
        oidc_session,
        name='oidc-session'),

    path('toggle-theme',
        toggle_theme,
        name='toggle-theme'),

]
