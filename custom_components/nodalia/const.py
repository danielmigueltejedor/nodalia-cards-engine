"""Constants for Nodalia Cards Engine."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "nodalia"
INTEGRATION_NAME: Final = "Nodalia Cards Engine"
INTEGRATION_VERSION: Final = "3.0.1-alpha.2"
API_VERSION: Final = 3
API_MIN_VERSION: Final = 1
API_MAX_VERSION: Final = 3

DATA_RUNTIME: Final = "runtime"
DATA_WEBSOCKET_REGISTERED: Final = "websocket_registered"

STORAGE_VERSION: Final = 1
STORAGE_KEY: Final = "nodalia"
STORAGE_SAVE_DELAY: Final = 1.0

DEFAULT_NOTIFICATION_PROFILE: Final = "default"
MAX_NOTIFICATION_PROFILES: Final = 20
MAX_NOTIFICATION_TARGETS: Final = 32
MAX_NOTIFICATION_WATCHED_ENTITIES: Final = 512
MAX_CLIMATE_SCHEDULES: Final = 128
MAX_CLIMATE_SLOTS: Final = 256
MAX_NOTIFICATION_INBOX: Final = 100

CAPABILITIES: Final = {
    "notifications": True,
    "notifications_background": True,
    "notifications_shared_dismissals": True,
    "notifications_external_alerts": True,
    "notifications_safe_templates": True,
    "notifications_deep_links": True,
    "notifications_inbox": True,
    "climate_schedules": True,
    "climate_schedule_apply": True,
    "climate_schedule_modes": True,
    "climate_overrides": True,
    "news_history": False,
    "vacuum_sessions": True,
    "notifications_preview": True,
    "notifications_snooze": True,
    "climate_schedule_preview": True,
    "weather_forecast_alerts": True,
    "frontend_bundle": False,
}
