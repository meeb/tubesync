"""
Sign in with an OpenID Connect provider.

This replaces the HTTP basic authentication prompt. TubeSync has no concept of
users, so a valid login is only remembered in the session. The exception is the
Django admin, which needs a user account. The subjects in `OIDC_ADMIN_SUBJECTS`
are signed in to one that belongs to them.
"""

from datetime import timedelta
from hashlib import sha256
from urllib.parse import urlencode, urljoin

from authlib.common.errors import AuthlibBaseError
from authlib.integrations.django_client import OAuth
from django.conf import settings
from django.contrib import auth
from django.http import HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.utils.http import url_has_allowed_host_and_scheme
from requests import RequestException


ADMIN_BACKEND = 'common.backends.OIDCAdminBackend'
CLIENT_NAME = 'tubesync'
OFFLINE_COOKIE_NAME = 'tubesync_oidc_offline'
SESSION_KEY = 'oidc'
TIMEOUT = 10  # Seconds


class LoginError(Exception):
    """
    Raised when the response from the provider can not be trusted.
    """


class ProviderError(Exception):
    """
    Raised when the provider is not reachable or not usable.
    """


class SubjectNotAllowedError(LoginError):
    """
    Raised when the login was valid, but this account may not use TubeSync.
    """


def get_client():
    """
    Not kept between logins, because it would also keep the metadata and could not
    notice that the provider is offline.
    """
    return OAuth().register(
        CLIENT_NAME,
        client_id=settings.OIDC_CLIENT_ID,
        client_secret=settings.OIDC_CLIENT_SECRET,
        issuer=settings.OIDC_ISSUER,
        server_metadata_url=(
            settings.OIDC_ISSUER.rstrip('/') + '/.well-known/openid-configuration'
        ),
        client_kwargs={
            'code_challenge_method': 'S256',
            'scope': 'openid',
            'timeout': TIMEOUT,
            'verify': settings.OIDC_CA_FILE or True,
        },
    )


def is_allowed(subject):
    allowed = settings.OIDC_ALLOWED_SUBJECTS
    return bool(subject) and (not allowed or subject in allowed)


def is_admin(subject):
    return is_allowed(subject) and subject in settings.OIDC_ADMIN_SUBJECTS


def get_admin_username(subject):
    """
    A subject is only unique for its issuer, and can be longer than a username.
    """
    digest = sha256(f'{settings.OIDC_ISSUER} {subject}'.encode()).hexdigest()
    return f'oidc-{digest}'


def sign_in_to_admin(request, subject):
    user = None
    if is_admin(subject):
        user = auth.authenticate(request, oidc_subject=subject)
    if user is not None:
        auth.login(request, user)
    elif ADMIN_BACKEND == request.session.get(auth.BACKEND_SESSION_KEY):
        # This browser was signed in to the admin with another subject
        request.session.flush()


def is_signed_in(request):
    """
    The settings are checked again for each request, so that changing them also
    applies to the existing sessions.
    """
    login = request.session.get(SESSION_KEY)
    return (
        login is not None
        and settings.OIDC_ISSUER == login['iss']
        and is_allowed(login['sub'])
    )


def login_required(request):
    """
    The response for a request that is not signed in.
    """
    # Only pages can take part in a login. Anything a page loads, such as images
    # or the WebSocket for the logs, would start a login that nobody finishes.
    if 'navigate' != request.headers.get('Sec-Fetch-Mode', 'navigate'):
        response = HttpResponse(status=401)
    else:
        url = reverse('common:oidc-login')
        if request.method in ('GET', 'HEAD'):
            # nginx sets this header when it asks about a page of its own
            page = request.headers.get('X-Original-URI') or request.get_full_path()
            url += '?' + urlencode({'next': page})
        response = HttpResponseRedirect(url)
    add_never_cache_headers(response)
    return response


def get_next_url(request, url):
    """
    Only return to pages of this site after the login.
    """
    if url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}):
        return url
    return reverse('sync:dashboard')


def get_redirect_uri(request):
    path = reverse('common:oidc-callback')
    if settings.OIDC_PUBLIC_URL:
        return urljoin(settings.OIDC_PUBLIC_URL, path)
    return request.build_absolute_uri(path)


def start_login(request):
    """
    Returns the URL of the provider that the browser has to visit.
    """
    client = get_client()
    redirect_uri = get_redirect_uri(request)
    try:
        login = client.create_authorization_url(redirect_uri)
    except (AuthlibBaseError, RequestException) as e:
        raise ProviderError(str(e)) from e
    # Kept together with the state, so that each browser tab has its own
    client.save_authorize_data(
        request,
        redirect_uri=redirect_uri,
        next=get_next_url(request, request.GET.get('next')),
        **login,
    )
    return login['url']


def finish_login(request):
    """
    Returns the URL of the page that started the login.
    """
    client = get_client()
    login = client.framework.get_state_data(request.session, request.GET.get('state'))
    try:
        # Verifies the state, nonce, signature, issuer, audience and lifetime
        token = client.authorize_access_token(request)
    except RequestException as e:
        raise ProviderError(str(e)) from e
    except (AuthlibBaseError, ValueError) as e:
        raise LoginError(str(e)) from e

    claims = token.get('userinfo') or {}
    subject = claims.get('sub')
    if not subject:
        raise LoginError('the provider did not identify the account')
    if not is_allowed(subject):
        raise SubjectNotAllowedError(
            f'subject is not in the list of allowed subjects: {subject}'
        )

    # A new session ID, in case someone else knows the one used until now
    request.session.cycle_key()
    # Before the session is changed, because this can replace it
    sign_in_to_admin(request, subject)
    request.session[SESSION_KEY] = {'iss': claims['iss'], 'sub': subject}
    request.session.set_expiry(
        timezone.now() + timedelta(seconds=settings.OIDC_SESSION_AGE)
    )
    # Nothing else removes the sessions of logins that were never finished
    request.session.clear_expired()
    return login['next']
