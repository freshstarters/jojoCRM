from django.apps import AppConfig


class MainappConfig(AppConfig):
    name = 'mainapp'

    def ready(self):
        from . import signals  # noqa: F401
        from .service.campaign_seed_service import register_campaign_seed_extension
        from .service.commercial_seed_service import register_commercial_seed_extension
        from .service.tag_seed_service import register_tag_seed_extension

        register_commercial_seed_extension()
        register_campaign_seed_extension()
        register_tag_seed_extension()
