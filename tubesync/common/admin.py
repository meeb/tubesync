from django.contrib import admin

from .models import HatSyslogArchivePolicy


@admin.register(HatSyslogArchivePolicy)
class HatSyslogArchivePolicyAdmin(admin.ModelAdmin):
    list_display = ('archive_enabled', 'keep_archives')

    def has_add_permission(self, request):
        return (
            super().has_add_permission(request)
            and not HatSyslogArchivePolicy.objects.exists()
        )
