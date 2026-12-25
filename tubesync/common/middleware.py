from django.conf import settings
from basicauth.middleware import BasicAuthMiddleware as BaseBasicAuthMiddleware
from . import oidc


class BasicAuthMiddleware(BaseBasicAuthMiddleware):
    def process_request(self, request):
        bypass_uris = getattr(settings, 'BASICAUTH_ALWAYS_ALLOW_URIS', [])
        if request.path in bypass_uris:
            return None
        return super().process_request(request)


class OIDCMiddleware(BasicAuthMiddleware):
    """
    Require an OpenID Connect login when a provider is configured.

    Without a provider this is exactly the HTTP basic authentication from above.
    With a provider the basic credentials are only accepted when they were also
    configured, and browsers are only asked for them while it is offline.
    """

    def process_request(self, request):
        if not settings.OIDC_ISSUER:
            return super().process_request(request)
        request.oidc_signed_in = oidc.is_signed_in(request)
        if request.oidc_signed_in:
            return None
        if request.path_info in settings.OIDC_ALWAYS_ALLOW_URIS:
            return None
        if not settings.BASICAUTH_DISABLE and (
            'Authorization' in request.headers
            or oidc.OFFLINE_COOKIE_NAME in request.COOKIES
        ):
            return super().process_request(request)
        return oidc.login_required(request)
