from django.apps import AppConfig


class ParrainageConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "parrainage"
    verbose_name = "Parrainage et codes promo"

    def ready(self):
        from . import signals  # noqa: F401
