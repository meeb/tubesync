import json
import time
from datetime import timedelta
from http import HTTPStatus
from unittest import mock
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import requests
from django.conf import settings
from django.contrib import auth
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import clear_script_prefix, set_script_prefix
from django.utils import timezone
from joserfc import jwt
from joserfc.jwk import RSAKey

from .oidc import OFFLINE_COOKIE_NAME
from .utils import validate_oidc_settings


ISSUER = 'https://id.example.com'
CLIENT_ID = 'tubesync-client'
CLIENT_SECRET = 'tubesync-secret'
SUBJECT = 'c0ffee00-subject'
BASIC_AUTH = 'Basic dXNlcjpwYXNz'  # user:pass

OIDC_SETTINGS = {
    'OIDC_ISSUER': ISSUER,
    'OIDC_CLIENT_ID': CLIENT_ID,
    'OIDC_CLIENT_SECRET': CLIENT_SECRET,
    'OIDC_ADMIN_SUBJECTS': (),
    'OIDC_ALLOWED_SUBJECTS': (),
    'OIDC_CA_FILE': None,
    'OIDC_PUBLIC_URL': '',
}


class FakeProvider:
    """
    Answers the back-channel requests that would be sent to a real provider.

    Only the network is replaced. Discovery, PKCE, signatures and the claims
    are still handled by the same code that runs in production.
    """

    signing_key = RSAKey.generate_key(2048, {'kid': 'test'}, private=True)
    other_key = RSAKey.generate_key(2048, {'kid': 'test'}, private=True)

    def __init__(self):
        self.available = True
        self.claims = {}
        self.issuer = ISSUER
        self.key = self.signing_key
        self.nonce = None
        self.token_requests = []

    def send(self, adapter, request, **kwargs):
        if not self.available:
            raise requests.ConnectionError('provider is offline')
        path = urlsplit(request.url).path
        if '/.well-known/openid-configuration' == path:
            return self.respond(
                request,
                {
                    'issuer': self.issuer,
                    'authorization_endpoint': f'{ISSUER}/authorize',
                    'token_endpoint': f'{ISSUER}/token',
                    'jwks_uri': f'{ISSUER}/jwks',
                    'id_token_signing_alg_values_supported': ['RS256'],
                },
            )
        if '/jwks' == path:
            return self.respond(
                request, {'keys': [self.signing_key.as_dict(private=False)]}
            )
        if '/token' == path:
            self.token_requests.append(dict(parse_qsl(request.body)))
            return self.respond(
                request,
                {
                    'access_token': 'access',
                    'token_type': 'Bearer',
                    'id_token': self.id_token(),
                },
            )
        raise AssertionError(f'unexpected request: {request.url}')

    def id_token(self):
        now = int(time.time())
        claims = {
            'iss': ISSUER,
            'sub': SUBJECT,
            'aud': CLIENT_ID,
            'iat': now,
            'exp': 300 + now,
            'nonce': self.nonce,
        }
        claims.update(self.claims)
        return jwt.encode({'alg': 'RS256', 'kid': 'test'}, claims, self.key)

    @staticmethod
    def respond(request, data):
        response = requests.Response()
        response.status_code = 200
        response.headers['Content-Type'] = 'application/json'
        response._content = json.dumps(data).encode()
        response.request = request
        response.url = request.url
        return response


class OIDCTestCase(TestCase):
    def setUp(self):
        self.provider = FakeProvider()
        provider = self.provider

        def send(adapter, request, **kwargs):
            return provider.send(adapter, request, **kwargs)

        patcher = mock.patch('requests.adapters.HTTPAdapter.send', new=send)
        patcher.start()
        self.addCleanup(patcher.stop)

        overrides = override_settings(**OIDC_SETTINGS)
        overrides.enable()
        self.addCleanup(overrides.disable)

    def start_login(self, next_url=None, **extra):
        query = {'next': next_url} if next_url else {}
        response = self.client.get('/oidc/login', query, **extra)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)
        params = {k: v[0] for k, v in parse_qs(urlsplit(response.url).query).items()}
        self.provider.nonce = params['nonce']
        return params

    def finish_login(self, params, **extra):
        query = {'code': 'code', 'state': params['state']}
        return self.client.get('/oidc/callback', query, **extra)

    def sign_in(self, next_url=None):
        return self.finish_login(self.start_login(next_url))


class OIDCDisabledTestCase(TestCase):
    def test_pages_stay_open(self):
        self.assertEqual(self.client.get('/sources').status_code, HTTPStatus.OK)

    def test_views_do_not_exist(self):
        for uri in ('/oidc/login', '/oidc/callback', '/oidc/logout'):
            with self.subTest(uri=uri):
                self.assertEqual(self.client.get(uri).status_code, HTTPStatus.NOT_FOUND)

    @override_settings(BASICAUTH_DISABLE=False, BASICAUTH_USERS={'user': 'pass'})
    def test_basic_authentication_is_unchanged(self):
        response = self.client.get('/sources')
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
        self.assertIn('WWW-Authenticate', response)
        response = self.client.get('/sources', HTTP_AUTHORIZATION=BASIC_AUTH)
        self.assertEqual(response.status_code, HTTPStatus.OK)


class OIDCGateTestCase(OIDCTestCase):
    def test_pages_redirect_to_login(self):
        response = self.client.get('/sources?page=2')
        self.assertRedirects(
            response,
            '/oidc/login?' + urlencode({'next': '/sources?page=2'}),
            fetch_redirect_response=False,
        )
        self.assertIn('no-store', response['Cache-Control'])

    def test_every_other_path_is_protected(self):
        for uri in ('/', '/admin/', '/admin/login/', '/robots.txt', '/missing'):
            with self.subTest(uri=uri):
                response = self.client.get(uri)
                self.assertEqual(response.status_code, HTTPStatus.FOUND)
                self.assertTrue(response.url.startswith('/oidc/login?'))

    def test_unsafe_methods_are_not_replayed(self):
        response = self.client.post('/source-add')
        self.assertRedirects(response, '/oidc/login', fetch_redirect_response=False)

    def test_subresources_are_refused(self):
        # An expired session must not start one login for each thumbnail
        response = self.client.get('/', headers={'sec-fetch-mode': 'no-cors'})
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
        self.assertNotIn('WWW-Authenticate', response)

    def test_healthcheck_stays_reachable(self):
        self.assertEqual(self.client.get('/healthcheck').content, b'ok')

    def test_url_prefix(self):
        # The test client does not do this part of the WSGI handler
        set_script_prefix('/tube/')
        self.addCleanup(clear_script_prefix)
        extra = {'SCRIPT_NAME': '/tube/'}
        response = self.client.get('/sources', **extra)
        self.assertRedirects(
            response,
            '/tube/oidc/login?' + urlencode({'next': '/tube/sources'}),
            fetch_redirect_response=False,
        )
        self.assertEqual(self.client.get('/healthcheck', **extra).content, b'ok')
        params = self.start_login(**extra)
        self.assertEqual(params['redirect_uri'], 'http://testserver/tube/oidc/callback')

    def test_basic_authentication_is_off_unless_configured(self):
        response = self.client.get('/sources', HTTP_AUTHORIZATION=BASIC_AUTH)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

    @override_settings(BASICAUTH_DISABLE=False, BASICAUTH_USERS={'user': 'pass'})
    def test_basic_authentication_remains_available_for_scripts(self):
        response = self.client.get('/sources', HTTP_AUTHORIZATION=BASIC_AUTH)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        response = self.client.get('/sources', HTTP_AUTHORIZATION='Basic bm86bm8=')
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
        # Browsers are sent to the provider instead of seeing the popup
        response = self.client.get('/sources')
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

    @override_settings(BASICAUTH_DISABLE=False, BASICAUTH_USERS={'user': 'pass'})
    def test_basic_authentication_replaces_an_offline_provider(self):
        # The provider worked before, so nothing may be remembered about it
        self.start_login()
        self.provider.available = False
        with self.assertLogs('tubesync', 'ERROR'):
            response = self.client.get('/oidc/login', {'next': '/tasks'})
        self.assertRedirects(response, '/tasks', fetch_redirect_response=False)
        response = self.client.get('/tasks')
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
        self.assertIn('WWW-Authenticate', response)
        response = self.client.get('/tasks', HTTP_AUTHORIZATION=BASIC_AUTH)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        # The provider is asked again soon
        del self.client.cookies[OFFLINE_COOKIE_NAME]
        response = self.client.get('/tasks')
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

    def test_offline_cookie_does_not_weaken_oidc_only(self):
        self.client.cookies[OFFLINE_COOKIE_NAME] = '1'
        response = self.client.get('/tasks', HTTP_AUTHORIZATION=BASIC_AUTH)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)


class OIDCLoginTestCase(OIDCTestCase):
    def test_authorization_request(self):
        params = self.start_login()
        self.assertEqual(params['client_id'], CLIENT_ID)
        self.assertEqual(params['response_type'], 'code')
        self.assertEqual(params['scope'], 'openid')
        self.assertEqual(params['code_challenge_method'], 'S256')
        self.assertEqual(params['redirect_uri'], 'http://testserver/oidc/callback')

    @override_settings(OIDC_PUBLIC_URL='https://tubesync.example.com/')
    def test_public_url(self):
        self.assertEqual(
            self.start_login()['redirect_uri'],
            'https://tubesync.example.com/oidc/callback',
        )

    def test_sign_in(self):
        response = self.sign_in('/sources?page=2')
        self.assertRedirects(response, '/sources?page=2', fetch_redirect_response=False)
        self.assertIn('code_verifier', self.provider.token_requests[0])
        response = self.client.get('/sources')
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertContains(response, '/oidc/logout')

    def test_session_id_changes_and_expires(self):
        params = self.start_login()
        before = self.client.session.session_key
        self.finish_login(params)
        after = self.client.session.session_key
        self.assertNotEqual(before, after)
        self.assertFalse(Session.objects.filter(pk=before).exists())
        self.assertLessEqual(
            Session.objects.get(pk=after).expire_date,
            timezone.now() + timedelta(seconds=settings.OIDC_SESSION_AGE),
        )

    def test_expired_sessions_are_removed(self):
        Session.objects.create(
            session_key='expired', session_data='', expire_date=timezone.now()
        )
        self.sign_in()
        self.assertFalse(Session.objects.filter(pk='expired').exists())

    def test_each_tab_returns_to_its_own_page(self):
        first = self.start_login('/sources')
        first_nonce = self.provider.nonce
        second = self.start_login('/tasks')
        self.assertEqual(self.finish_login(second).url, '/tasks')
        self.provider.nonce = first_nonce
        self.assertEqual(self.finish_login(first).url, '/sources')

    def test_next_must_be_local(self):
        for url in ('https://evil.example', '//evil.example', 'javascript:alert(1)'):
            with self.subTest(url=url):
                self.client.logout()
                self.assertEqual(self.sign_in(url).url, '/')

    def test_signed_in_users_skip_the_provider(self):
        self.sign_in()
        response = self.client.get('/oidc/login', {'next': '/tasks'})
        self.assertEqual(response.url, '/tasks')

    def test_provider_offline(self):
        self.provider.available = False
        with self.assertLogs('tubesync', 'ERROR'):
            response = self.client.get('/oidc/login')
        self.assertEqual(response.status_code, HTTPStatus.SERVICE_UNAVAILABLE)
        # the failure must not be cached
        self.provider.available = True
        self.start_login()

    def test_provider_with_another_issuer(self):
        self.provider.issuer = 'https://other.example.com'
        with self.assertLogs('tubesync', 'ERROR'):
            response = self.client.get('/oidc/login')
        self.assertEqual(response.status_code, HTTPStatus.SERVICE_UNAVAILABLE)


class OIDCCallbackTestCase(OIDCTestCase):
    def assertRejected(self, response, status=HTTPStatus.BAD_REQUEST):
        self.assertEqual(response.status_code, status)
        self.assertEqual(self.client.get('/sources').status_code, HTTPStatus.FOUND)

    def test_state_is_required(self):
        self.start_login()
        with self.assertLogs('tubesync', 'WARNING'):
            self.assertRejected(self.finish_login({'state': 'forged'}))

    def test_state_belongs_to_one_browser(self):
        params = self.start_login()
        self.client.cookies.clear()
        with self.assertLogs('tubesync', 'WARNING'):
            self.assertRejected(self.finish_login(params))

    def test_state_can_only_be_used_once(self):
        params = self.start_login()
        self.finish_login(params)
        with self.assertLogs('tubesync', 'WARNING'):
            response = self.finish_login(params)
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

    def test_error_from_provider(self):
        params = self.start_login()
        query = {
            'error': 'access_denied',
            'error_description': 'first\nsecond',
            'state': params['state'],
        }
        with self.assertLogs('tubesync', 'WARNING') as logs:
            response = self.client.get('/oidc/callback', query)
        self.assertRejected(response)
        # Anyone can send this, so it must not be able to add lines to the log
        self.assertNotIn('\n', logs.output[0])

    def test_invalid_id_tokens(self):
        now = int(time.time())
        invalid = {
            'issuer': {'iss': 'https://other.example.com'},
            'audience': {'aud': 'another-client'},
            'nonce': {'nonce': 'replayed'},
            'expired': {'exp': now - 3600, 'iat': now - 7200},
            'subject': {'sub': ''},
        }
        for name, claims in invalid.items():
            with self.subTest(claim=name):
                params = self.start_login()
                self.provider.claims = claims
                with self.assertLogs('tubesync', 'WARNING'):
                    self.assertRejected(self.finish_login(params))

    def test_invalid_signature(self):
        params = self.start_login()
        self.provider.key = self.provider.other_key
        with self.assertLogs('tubesync', 'WARNING'):
            self.assertRejected(self.finish_login(params))

    @override_settings(OIDC_ALLOWED_SUBJECTS=('someone-else',))
    def test_subject_not_allowed(self):
        params = self.start_login()
        with self.assertLogs('tubesync', 'WARNING') as logs:
            response = self.finish_login(params)
        self.assertRejected(response, HTTPStatus.FORBIDDEN)
        # the administrator needs this value to allow the account
        self.assertIn(SUBJECT, logs.output[0])

    def test_configuration_changes_apply_to_existing_sessions(self):
        self.sign_in()
        changes = (
            {'OIDC_ALLOWED_SUBJECTS': ('someone-else',)},
            {'OIDC_ISSUER': 'https://other.example.com'},
        )
        for change in changes:
            with self.subTest(change=change), override_settings(**change):
                self.assertEqual(
                    self.client.get('/sources').status_code, HTTPStatus.FOUND
                )
        with override_settings(OIDC_ALLOWED_SUBJECTS=(SUBJECT,)):
            self.assertEqual(self.client.get('/sources').status_code, HTTPStatus.OK)


class OIDCAdminTestCase(OIDCTestCase):
    def assertAdmin(self, **extra):
        self.assertEqual(self.client.get('/admin/', **extra).status_code, HTTPStatus.OK)

    def assertNotAdmin(self, **extra):
        # The login form of the admin, not the provider
        self.assertRedirects(
            self.client.get('/admin/', **extra),
            '/admin/login/?next=/admin/',
            fetch_redirect_response=False,
        )

    def test_nobody_is_an_admin_by_default(self):
        self.sign_in()
        self.assertNotAdmin()
        self.assertFalse(get_user_model().objects.exists())

    @override_settings(OIDC_ADMIN_SUBJECTS=('someone-else',))
    def test_other_subjects_are_not_admins(self):
        self.sign_in()
        self.assertEqual(self.client.get('/sources').status_code, HTTPStatus.OK)
        self.assertNotAdmin()
        self.assertFalse(get_user_model().objects.exists())

    @override_settings(OIDC_ADMIN_SUBJECTS=(SUBJECT,))
    def test_sign_in(self):
        response = self.sign_in('/admin/')
        self.assertRedirects(response, '/admin/')
        self.assertContains(self.client.get('/admin/'), SUBJECT)
        self.assertEqual(self.client.get('/sources').status_code, HTTPStatus.OK)
        user = get_user_model().objects.get()
        self.assertFalse(user.has_usable_password())
        self.assertLessEqual(
            self.client.session.get_expiry_age(), settings.OIDC_SESSION_AGE
        )

    @override_settings(OIDC_ADMIN_SUBJECTS=(SUBJECT,))
    def test_the_account_is_reused(self):
        self.sign_in()
        self.client.post('/oidc/logout')
        self.sign_in()
        self.assertAdmin()
        self.assertEqual(get_user_model().objects.count(), 1)

    @override_settings(OIDC_ADMIN_SUBJECTS=(SUBJECT,))
    def test_sign_out(self):
        self.sign_in()
        self.client.post('/oidc/logout')
        response = self.client.get('/admin/')
        self.assertTrue(response.url.startswith('/oidc/login?'))

    @override_settings(OIDC_ADMIN_SUBJECTS=(SUBJECT,))
    def test_changes_made_in_the_admin_are_kept(self):
        self.sign_in()
        users = get_user_model().objects
        for change in ({'is_staff': False}, {'is_staff': True, 'is_active': False}):
            with self.subTest(change=change):
                users.update(**change)
                self.assertNotAdmin()
                self.client.post('/oidc/logout')
                self.sign_in()
                self.assertNotAdmin()
        # An account that is not active is not even signed in
        self.assertNotIn(auth.SESSION_KEY, self.client.session)

    @override_settings(OIDC_ADMIN_SUBJECTS=(SUBJECT,))
    def test_configuration_changes_apply_to_existing_sessions(self):
        self.sign_in()
        self.assertAdmin()
        with override_settings(OIDC_ADMIN_SUBJECTS=()):
            self.assertNotAdmin()
            self.assertEqual(self.client.get('/sources').status_code, HTTPStatus.OK)
        # The basic authentication gets past the login that these would require
        basic = {'BASICAUTH_DISABLE': False, 'BASICAUTH_USERS': {'user': 'pass'}}
        changes = (
            {'OIDC_ISSUER': ''},
            {'OIDC_ALLOWED_SUBJECTS': ('someone-else',)},
            {'OIDC_ISSUER': 'https://other.example.com'},
        )
        for change in changes:
            with self.subTest(change=change), override_settings(**basic, **change):
                self.assertNotAdmin(HTTP_AUTHORIZATION=BASIC_AUTH)
        self.assertAdmin()

    @override_settings(OIDC_ADMIN_SUBJECTS=(SUBJECT,))
    def test_another_subject_does_not_inherit_the_admin(self):
        first = self.start_login()
        first_nonce = self.provider.nonce
        second = self.start_login()
        second_nonce = self.provider.nonce
        self.provider.nonce = first_nonce
        self.finish_login(first)
        self.assertAdmin()
        self.provider.nonce = second_nonce
        self.provider.claims = {'sub': 'someone-else'}
        self.finish_login(second)
        self.assertEqual(self.client.get('/sources').status_code, HTTPStatus.OK)
        self.assertNotAdmin()

    @override_settings(OIDC_ADMIN_SUBJECTS=(SUBJECT,))
    def test_password_login_is_unchanged(self):
        get_user_model().objects.create_superuser('local', password='local-password')
        self.provider.claims = {'sub': 'someone-else'}
        self.sign_in()
        self.assertNotAdmin()
        login = {'username': 'local', 'password': 'local-password'}
        response = self.client.post('/admin/login/?next=/admin/', login)
        self.assertRedirects(response, '/admin/')

    @override_settings(OIDC_ADMIN_SUBJECTS=(SUBJECT,))
    def test_the_account_has_no_password_login(self):
        self.sign_in()
        username = get_user_model().objects.get().get_username()
        self.client.post('/oidc/logout')
        self.provider.claims = {'sub': 'someone-else'}
        self.sign_in()
        for password in ('', '!', SUBJECT):
            with self.subTest(password=password):
                self.client.post(
                    '/admin/login/', {'username': username, 'password': password}
                )
                self.assertNotAdmin()


class OIDCLogoutTestCase(OIDCTestCase):
    def test_sign_out(self):
        self.sign_in()
        key = self.client.session.session_key
        response = self.client.get('/oidc/logout')
        self.assertContains(response, 'method="post"')
        self.assertEqual(self.client.get('/sources').status_code, HTTPStatus.OK)

        response = self.client.post('/oidc/logout')
        self.assertRedirects(response, '/oidc/logout')
        self.assertFalse(Session.objects.filter(pk=key).exists())
        self.assertEqual(self.client.get('/sources').status_code, HTTPStatus.FOUND)

    def test_csrf_token_is_required(self):
        self.sign_in()
        self.client.handler.enforce_csrf_checks = True
        response = self.client.post('/oidc/logout')
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)


class OIDCSessionCheckTestCase(OIDCTestCase):
    """The endpoint nginx uses to protect the web server logs."""

    def setUp(self):
        super().setUp()
        self.original = {'x-original-uri': '/web-logs/index.html'}

    def test_signed_out(self):
        response = self.client.get('/oidc/session', headers=self.original)
        self.assertRedirects(
            response,
            '/oidc/login?' + urlencode({'next': '/web-logs/index.html'}),
            fetch_redirect_response=False,
        )

    def test_websocket(self):
        headers = {**self.original, 'sec-fetch-mode': 'websocket'}
        response = self.client.get('/oidc/session', headers=headers)
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)

    def test_signed_in(self):
        self.sign_in()
        response = self.client.get('/oidc/session', headers=self.original)
        self.assertEqual(response.status_code, HTTPStatus.NO_CONTENT)
        self.assertIn('no-store', response['Cache-Control'])


class OIDCConfigurationTestCase(SimpleTestCase):
    def test_disabled(self):
        validate_oidc_settings('', '', '')

    def test_complete(self):
        validate_oidc_settings(ISSUER, CLIENT_ID, CLIENT_SECRET)

    def test_incomplete_configuration_does_not_fail_open(self):
        incomplete = (
            (ISSUER, '', ''),
            (ISSUER, CLIENT_ID, ''),
            ('', CLIENT_ID, CLIENT_SECRET),
        )
        for values in incomplete:
            with (
                self.subTest(values=values),
                self.assertRaises(ImproperlyConfigured),
            ):
                validate_oidc_settings(*values)

    def test_issuer_requires_https(self):
        with self.assertRaises(ImproperlyConfigured):
            validate_oidc_settings('http://id.example.com', CLIENT_ID, CLIENT_SECRET)
