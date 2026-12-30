from django.apps import AppConfig


class CockpitConfig(AppConfig):
    """Operator view of the running stack. Installed by config.settings.cockpit only."""

    name = "apps.cockpit"
    label = "cockpit"
