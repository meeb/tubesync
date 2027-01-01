from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import BaseBackend
from django.contrib.auth.hashers import make_password

from . import oidc


class OIDCAdminBackend(BaseBackend):
    """
    Sign in to the Django admin with an OpenID Connect login.

    Only the subjects in `OIDC_ADMIN_SUBJECTS` get an account. It has no usable
    password, so it only works together with the provider.
    """

    def authenticate(self, request, oidc_subject=None):
        if not oidc.is_admin(oidc_subject):
            return None
        user_model = get_user_model()
        # Only the defaults for a new account, to keep changes made in the admin
        user, _ = user_model.objects.get_or_create(
            username=oidc.get_admin_username(oidc_subject),
            defaults={
                'first_name': oidc_subject[:150],
                'is_staff': True,
                'is_superuser': True,
                'password': make_password(None),
            },
        )
        return user if user.is_active else None

    def get_user(self, user_id):
        """
        Called for each request, so that changing the settings also applies to the
        existing sessions.
        """
        usernames = [
            oidc.get_admin_username(subject)
            for subject in settings.OIDC_ADMIN_SUBJECTS
            if oidc.is_admin(subject)
        ]
        return (
            get_user_model()
            .objects.filter(pk=user_id, is_active=True, username__in=usernames)
            .first()
        )
