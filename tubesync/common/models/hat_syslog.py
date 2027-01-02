from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _

from ..hat_syslog import (
    ArchivePolicy,
    get_archive_policy_file,
    write_archive_policy,
)


class HatSyslogArchivePolicy(models.Model):
    """
    Singleton policy for hat-syslog archive retention and archiving.

    Saving this model writes the policy file read by the periodic cleanup
    task and the hat-syslog-server service script.
    """

    id = models.PositiveSmallIntegerField(
        primary_key=True,
        default=1,
        editable=False,
    )
    archive_enabled = models.BooleanField(
        _('archive enabled'),
        default=True,
        help_text=_(
            'Enable hat-syslog-server database archiving. When disabled, old '
            'log rows are deleted instead of being archived to syslog.db.<n> files.'
        ),
    )
    keep_archives = models.PositiveIntegerField(
        _('keep archives'),
        null=True,
        blank=True,
        default=5,
        help_text=_(
            'Number of newest syslog.db.<n> archive files to keep; older '
            'archives are deleted. Leave empty to keep all archives.'
        ),
    )

    class Meta:
        verbose_name = _('hat-syslog archive policy')
        verbose_name_plural = _('hat-syslog archive policies')

    def __str__(self):
        return 'hat-syslog archive policy'

    def to_policy(self) -> ArchivePolicy:
        return ArchivePolicy(
            archive_enabled=self.archive_enabled,
            keep_archives=self.keep_archives,
        )

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)
        write_archive_policy(self.to_policy())


@receiver(post_delete, sender=HatSyslogArchivePolicy)
def delete_archive_policy_file(sender, instance, **kwargs):
    get_archive_policy_file().unlink(missing_ok=True)
