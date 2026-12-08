from unittest import mock

from django.forms import ValidationError
from django.test import SimpleTestCase
from requests.exceptions import ConnectionError as RequestsConnectionError

from sync.choices import Val, MediaServerType
from sync.mediaservers import JellyfinMediaServer
from sync.models import MediaServer


class JellyfinValidateTestCase(SimpleTestCase):
    def setUp(self):
        self.mediaserver = MediaServer(
            server_type=Val(MediaServerType.JELLYFIN),
            host='jellyfin.invalid',
            port=8096,
            options={'token': 'token', 'libraries': 'abc'},
        )

    def response(self, status_code, data=None):
        response = mock.Mock(status_code=status_code)
        response.json.return_value = data
        return response

    def validate_messages(self, side_effect):
        with (
            mock.patch.object(
                JellyfinMediaServer,
                'make_request',
                side_effect=side_effect,
            ),
            self.assertRaises(ValidationError) as cm,
        ):
            self.mediaserver.validate()
        return cm.exception.messages

    def test_unexpected_status_code(self):
        self.assertEqual(
            self.validate_messages([self.response(401)]),
            ['Failed to connect to Jellyfin server: 401'],
        )

    def test_missing_items(self):
        self.assertEqual(
            self.validate_messages([self.response(200, {})]),
            ['Jellyfin Media Server returned unexpected data.'],
        )

    def test_connection_error(self):
        self.assertEqual(
            self.validate_messages(RequestsConnectionError('refused')),
            ['Connection error: refused'],
        )

    def test_unknown_library(self):
        data = {'Items': [{'Id': 'xyz', 'Name': 'Videos'}]}
        message = (
            'One or more of your specified library IDs do not exist on your '
            'Jellyfin Media Server. Your valid libraries are: "Videos" with '
            'ID "xyz"'
        )
        self.assertEqual(
            self.validate_messages([self.response(200, data)]),
            [message],
        )

    def test_valid(self):
        data = {'Items': [{'Id': 'abc', 'Name': 'Videos'}]}
        with mock.patch.object(
            JellyfinMediaServer,
            'make_request',
            return_value=self.response(200, data),
        ):
            self.assertIs(self.mediaserver.validate(), True)
