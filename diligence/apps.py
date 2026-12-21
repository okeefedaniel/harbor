from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class DiligenceConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'diligence'
    verbose_name = _('Diligence')

    def ready(self):
        from .notifications import register_types

        register_types()
