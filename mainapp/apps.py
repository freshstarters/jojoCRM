from django.apps import AppConfig


class MainappConfig(AppConfig):
    name = 'mainapp'

    def ready(self):
        from . import signals  # noqa: F401
        from .service.campaign_seed_service import register_campaign_seed_extension
        from .service.commercial_seed_service import register_commercial_seed_extension
        from .service.sprint4_seed_service import (
            register_sprint4_post_tag_extensions,
            register_sprint4_pre_tag_extensions,
        )
        from .service.sprint5_seed_service import register_sprint5_seed_extension
        from .service.sprint6_seed_service import register_sprint6_seed_extension
        from .service.sprint7_seed_service import register_sprint7_seed_extension
        from .service.pack_objects_seed_service import register_pack_objects_batch1_seed_extension
        from .service.tag_seed_service import register_tag_seed_extension

        register_commercial_seed_extension()
        register_sprint4_pre_tag_extensions()
        register_campaign_seed_extension()
        register_tag_seed_extension()
        register_sprint4_post_tag_extensions()
        register_sprint5_seed_extension()
        register_sprint6_seed_extension()
        register_sprint7_seed_extension()
        register_pack_objects_batch1_seed_extension()
