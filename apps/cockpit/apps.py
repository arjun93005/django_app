from django.apps import AppConfig


class CockpitConfig(AppConfig):
    """Local-only observation deck. Installed by config.settings.dev, never in production."""

    name = "apps.cockpit"
    label = "cockpit"
