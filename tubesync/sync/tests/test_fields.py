import logging
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core import serializers
from django.test import TestCase

from sync.choices import Val, YouTube_SourceType
from sync.fields import CommaSepChoice
from sync.models import Source


class CommaSepChoiceFieldTestCase(TestCase):
    def setUp(self):
        # Disable general logging for test case
        logging.disable(logging.CRITICAL)
        self.field = Source._meta.get_field('sponsorblock_categories')
        source = Source.objects.create(
            source_type=Val(YouTube_SourceType.CHANNEL),
            key='testkey',
            name='testname',
            directory='testdirectory',
            sponsorblock_categories=['sponsor', 'preview'],
        )
        self.source = Source.objects.get(pk=source.pk)

    def _restore(self, value):
        data = serializers.serialize('python', [self.source])
        data[0]['fields']['sponsorblock_categories'] = value
        for item in serializers.deserialize('python', data):
            item.save()
        return Source.objects.get(pk=self.source.pk).sponsorblock_categories

    def test_restore_current_format(self):
        for value, expected in (
            ('sponsor,preview', ['sponsor', 'preview']),
            ('intro', ['intro']),
            ('all', ['all']),
            ('', []),
        ):
            with self.subTest(value=value):
                self.assertEqual(self._restore(value).selected_choices, expected)

    def test_restore_legacy_format(self):
        for selected in (['sponsor', 'preview'], ['intro'], ['all'], []):
            with self.subTest(selected=selected):
                # the default representation, as older versions wrote it
                value = repr(
                    self.source.sponsorblock_categories._replace(
                        selected_choices=selected
                    )
                )
                self.assertTrue(value.startswith('CommaSepChoice(allow_all='))
                self.assertEqual(self.field.to_python(value), selected)
                self.assertEqual(self._restore(value).selected_choices, selected)

    def test_only_literal_values_are_accepted(self):
        for value in (
            'CommaSepChoice(',
            'CommaSepChoice()',
            'CommaSepChoice(selected_choices=None)',
            "CommaSepChoice(selected_choices='sponsor')",
            'CommaSepChoice(selected_choices=[1])',
            'CommaSepChoice(selected_choices=[str(1)])',
            "CommaSepChoice(selected_choices=['sponsor']).selected_choices",
            "CommaSepChoice(**{'selected_choices': ['sponsor']})",
            'CommaSepChoice(selected_choices=' + '[' * 1000 + ']' * 1000 + ')',
        ):
            with self.subTest(value=value[:80]):
                self.assertEqual(self.field.to_python(value), value)
                self.assertEqual(self.field.to_python([value]), [value])

    def test_values_that_are_not_text(self):
        self.assertIsNone(self.field.to_python(None))
        self.assertEqual(self.field.to_python(['sponsor']), ['sponsor'])
        self.assertEqual(
            self.field.to_python(CommaSepChoice(selected_choices=['intro'])),
            ['intro'],
        )

    def test_admin_filter_uses_the_value_as_text(self):
        user = User.objects.create_user('viewer', is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename='view_source'))
        self.client.force_login(user)
        for value, count in (
            ('sponsor,preview', 1),
            ('intro', 0),
            ("CommaSepChoice(selected_choices=['sponsor'])", 0),
            ('CommaSepChoice(selected_choices=[self.probe()])', 0),
        ):
            with (
                self.subTest(value=value),
                patch.object(
                    self.field, 'probe', create=True, return_value='sponsor'
                ) as probe,
            ):
                response = self.client.get(
                    '/admin/sync/source/', {self.field.name: value}
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context['cl'].result_count, count)
                probe.assert_not_called()
