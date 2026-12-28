from functools import wraps
from random import random
from django.conf import settings
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe
from django.views.generic import View
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseServerError,
    HttpResponseRedirect,
)
from django.core.exceptions import PermissionDenied
from django.db import connection
from . import oidc
from .logger import log
from .utils import get_client_ip
from .context_processors import THEME_COOKIE_NAME


def toggle_theme(request):
    """
    Toggle between light and dark theme by setting a cookie.
    Redirects back to the referring page or dashboard.
    """
    current_theme = request.COOKIES.get(THEME_COOKIE_NAME, 'light')
    new_theme = 'dark' if current_theme == 'light' else 'light'
    redirect_url = request.META.get('HTTP_REFERER', '/')
    response = HttpResponseRedirect(redirect_url)
    response.set_cookie(
        THEME_COOKIE_NAME,
        new_theme,
        max_age=365 * 24 * 60 * 60,  # 1 year
        samesite='Lax',
    )
    return response


def error403(request, *args, **kwargs):
    return render(request, 'error403.html', status=403) 


def error404(request, *args, **kwargs):
    return render(request, 'error404.html', status=404) 


def error500(request, *args, **kwargs):
    return render(request, 'error500.html', status=500) 


def oidc_view(view):
    """
    The view only exists when an OpenID Connect provider is configured, and its
    responses are never cached.
    """

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not settings.OIDC_ISSUER:
            raise Http404
        return view(request, *args, **kwargs)

    return never_cache(wrapper)


def oidc_error(request, message, status):
    return render(request, 'oidc-error.html', {'message': message}, status=status)


def oidc_offline(request, error):
    log.error(f'OpenID Connect provider is not usable: {str(error)!r}')
    if settings.BASICAUTH_DISABLE:
        return oidc_error(
            request, 'The login provider is not available. Try again later.', 503
        )
    # Let the page itself ask for the HTTP basic authentication, for a few minutes
    response = redirect(oidc.get_next_url(request, request.GET.get('next')))
    response.set_cookie(
        oidc.OFFLINE_COOKIE_NAME, '1', max_age=300, httponly=True, samesite='Lax'
    )
    return response


@oidc_view
@require_safe
def oidc_login(request):
    if request.oidc_signed_in:
        return redirect(oidc.get_next_url(request, request.GET.get('next')))
    try:
        return redirect(oidc.start_login(request))
    except oidc.ProviderError as e:
        return oidc_offline(request, e)


@oidc_view
@require_safe
def oidc_callback(request):
    try:
        return redirect(oidc.finish_login(request))
    except oidc.ProviderError as e:
        return oidc_offline(request, e)
    except oidc.SubjectNotAllowedError as e:
        log.warning(f'OpenID Connect login refused: {str(e)!r}')
        return oidc_error(request, 'This account can not access TubeSync.', 403)
    except oidc.LoginError as e:
        log.warning(f'OpenID Connect login failed: {str(e)!r}')
        return oidc_error(request, 'Your login could not be verified.', 400)


@oidc_view
@require_http_methods(['GET', 'HEAD', 'POST'])
def oidc_logout(request):
    if 'POST' == request.method:
        request.session.flush()
        return redirect('common:oidc-logout')
    return render(request, 'oidc-logout.html')


@oidc_view
@require_safe
def oidc_session(request):
    """
    Used by nginx to protect the pages that are not served by Django. The
    middleware has already refused everyone who is not signed in.
    """
    return HttpResponse(status=204)


class HealthCheckView(View):
    """
    A basic healthcheck view. SELECTs a random int via the database connection
    and verifies it matches. This checks that the application server, django and
    the database connection are all working correctly.
    """

    ALLOWED_IPS = settings.HEALTHCHECK_ALLOWED_IPS

    def get(self, request, *args, **kwargs):
        if settings.HEALTHCHECK_FIREWALL:
            client_ip = get_client_ip(request)
            if client_ip not in self.ALLOWED_IPS:
                raise PermissionDenied
        randomint = int(random() * (10 ** 10))
        with connection.cursor() as cursor:
            cursor.execute(f'select {randomint}')
            row = cursor.fetchone()
        try:
            pong = row[0]
        except IndexError:
            pong = False
        if str(pong) != str(randomint):
            err = 'Failed healtcheck, expected "{}" got "{}"'
            return HttpResponseServerError(err.format(randomint, pong))
        else:
            return HttpResponse('ok')
