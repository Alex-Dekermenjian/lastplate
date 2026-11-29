from django.apps import AppConfig


class MarketplaceConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'marketplace'

    def ready(self):
        # LP-86: cached public pages are deleted when offers change.
        from . import signals  # noqa: F401
