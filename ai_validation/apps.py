from django.apps import AppConfig

class AiValidationConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'ai_validation'

    def ready(self):
        from .platform_metrics import register_platform_collector
        register_platform_collector()