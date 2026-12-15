"""Regression tests for security, bug, and performance audit fixes."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest

ROOT = Path(__file__).parents[2] / "custom_components" / "nodalia"
PACKAGE = "nodalia_audit_tests"


def _load_engine_modules():
    package = ModuleType(PACKAGE)
    package.__path__ = [str(ROOT)]
    sys.modules[PACKAGE] = package

    ha_names = [
        "homeassistant",
        "homeassistant.core",
        "homeassistant.exceptions",
        "homeassistant.helpers",
        "homeassistant.helpers.event",
        "homeassistant.helpers.start",
        "homeassistant.helpers.storage",
        "homeassistant.util",
        "homeassistant.util.dt",
    ]
    saved = {name: sys.modules.get(name) for name in ha_names}
    for name in ha_names:
        sys.modules[name] = ModuleType(name)

    sys.modules["homeassistant.core"].HomeAssistant = object
    sys.modules["homeassistant.core"].Event = object
    sys.modules["homeassistant.exceptions"].HomeAssistantError = RuntimeError
    sys.modules["homeassistant.helpers.event"].async_track_state_change_event = lambda *_: (lambda: None)
    sys.modules["homeassistant.helpers.event"].async_track_time_interval = lambda *_: (lambda: None)
    sys.modules["homeassistant.helpers.event"].async_track_point_in_time = lambda *_: (lambda: None)
    sys.modules["homeassistant.helpers.start"].async_at_started = lambda *_: (lambda: None)
    sys.modules["homeassistant.helpers.storage"].Store = object
    sys.modules["homeassistant.util.dt"].utcnow = lambda: datetime.now(timezone.utc)
    sys.modules["homeassistant.util.dt"].now = lambda: datetime.now(timezone.utc)
    sys.modules["homeassistant.util.dt"].as_local = lambda dt: dt.astimezone(timezone.utc)
    sys.modules["homeassistant.util"].dt = sys.modules["homeassistant.util.dt"]

    def load(name: str):
        spec = importlib.util.spec_from_file_location(f"{PACKAGE}.{name}", ROOT / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    modules = {
        name: load(name)
        for name in (
            "const",
            "storage",
            "climate_engine",
            "notification_engine",
            "climate",
            "notifications",
            "capabilities",
        )
    }
    for name, previous in saved.items():
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
    return modules


MOD = _load_engine_modules()


class _MemoryStorage:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    def get(self, section: str, key: str, default=None):
        return deepcopy(self.rows.get(section, {}).get(key, default))

    def get_readonly(self, section: str, key: str, default=None):
        return self.rows.get(section, {}).get(key, default)

    def get_section(self, section: str):
        return deepcopy(self.rows.get(section, {}))

    def set_delayed(self, section: str, key: str, value) -> None:
        self.rows.setdefault(section, {})[key] = deepcopy(value)

    async def async_set(self, section: str, key: str, value) -> None:
        await asyncio.sleep(0)
        self.set_delayed(section, key, value)

    async def async_delete(self, section: str, key: str) -> bool:
        bucket = self.rows.get(section)
        if not isinstance(bucket, dict) or key not in bucket:
            return False
        del bucket[key]
        return True

    async def async_flush(self) -> None:
        pass


class _SlowNotifyServices:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def has_service(self, domain: str, service: str) -> bool:
        return domain == "notify"

    async def async_call(self, domain: str, service: str, data: dict, **_kwargs):
        await asyncio.sleep(0.01)
        self.calls.append((domain, service, data))


class AuditRegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_render_template_prevents_second_order_injection(self) -> None:
        engine = MOD["notification_engine"]
        rendered = engine.render_template(
            "Event: {source}",
            {
                "source": "Door {sensor.secret_pin}",
                "sensor.secret_pin": "9876",
            },
        )
        self.assertEqual(rendered, "Event: Door {sensor.secret_pin}")
        self.assertNotIn("9876", rendered)

    def test_safe_url_rejects_control_chars_backslashes_and_empty_hosts(self) -> None:
        engine = MOD["notification_engine"]
        for bad in (
            "",
            "//evil.example/path",
            "/\\evil.example/path",
            "/lovelace/0\r\nX-Injected: 1",
            "https://example.com/\x00foo",
            "https://",
            "http://",
            "javascript:alert(1)",
        ):
            with self.subTest(url=bad):
                self.assertFalse(engine._safe_url(bad))
        for good in ("/lovelace/home", "https://example.com/alerts", "http://192.168.1.2:8123/lovelace"):
            with self.subTest(url=good):
                self.assertTrue(engine._safe_url(good))

    def test_evaluate_transition_uses_lazy_template_provider_only_on_match(self) -> None:
        engine = MOD["notification_engine"]
        profile = engine.normalize_profile(
            {
                "enabled": True,
                "notify": {"enabled": True, "entities": ["notify.phone"], "min_severity": "info"},
                "entities": {"door": ["binary_sensor.front_door"]},
            }
        )
        calls = 0

        def provider():
            nonlocal calls
            calls += 1
            return {"extra": "ok"}

        self.assertEqual(
            engine.evaluate_transition(
                profile,
                "binary_sensor.front_door",
                "off",
                "off",
                {"friendly_name": "Front"},
                {"friendly_name": "Front"},
                template_values_provider=provider,
            ),
            [],
        )
        self.assertEqual(calls, 0)

        alerts = engine.evaluate_transition(
            profile,
            "binary_sensor.front_door",
            "off",
            "on",
            {"friendly_name": "Front"},
            {"friendly_name": "Front"},
            template_values_provider=provider,
        )
        self.assertEqual(len(alerts), 1)
        self.assertEqual(calls, 1)

    def test_evaluate_forecasts_handles_string_threshold_and_lowercase_z(self) -> None:
        engine = MOD["notification_engine"]
        now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
        profile = engine.normalize_profile(
            {
                "enabled": True,
                "notify": {"enabled": True, "entities": ["notify.phone"], "min_severity": "info"},
                "entities": {"weather": ["weather.home"]},
            }
        )
        profile["thresholds"]["rain_probability"] = "60"
        row = {"datetime": "2026-12-15T11:00:00z", "condition": "cloudy", "precipitation_probability": 75}
        alerts = engine.evaluate_forecasts(profile, "weather.home", [row], {"friendly_name": "Home"}, now)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["kind"], "rain")

    def test_parse_until_handles_trailing_z_only(self) -> None:
        climate_engine = MOD["climate_engine"]
        self.assertIsNotNone(climate_engine.parse_until("2026-12-15T12:00:00Z"))
        self.assertIsNotNone(climate_engine.parse_until("2026-12-15T12:00:00z"))
        self.assertIsNone(climate_engine.parse_until("2026-Z-15T12:00:00"))

    async def test_dismiss_rejects_unknown_profiles_and_delete_cleans_runtime(self) -> None:
        storage = _MemoryStorage()
        hass = SimpleNamespace(states={}, services=_SlowNotifyServices(), config=SimpleNamespace(language="en"))
        manager = MOD["notifications"].NodaliaNotificationManager(hass, storage)
        await manager.async_set_profile("home", {"enabled": True})

        await manager.async_dismiss("default", "door:binary_sensor.front")
        await manager.async_dismiss("home", "door:binary_sensor.front")
        with self.assertRaises(ValueError):
            await manager.async_dismiss("nonexistent_spam_profile", "door:binary_sensor.front")

        await manager.async_append_inbox("home", {"id": "door:binary_sensor.front", "kind": "door", "message": "Open"})
        storage.set_delayed("notification_runtime", "snoozed", {"home": {"door:binary_sensor.front": 9999999999.0}})
        storage.set_delayed("notification_runtime", "cooldowns", {"home": {"door": 9999999999.0}})

        self.assertTrue(manager.is_snoozed("HOME", " door:binary_sensor.front "))
        self.assertEqual(manager.health_counters(), {"profile_count": 1, "inbox_count": 1})
        self.assertTrue(manager.profile_enabled("HOME"))

        self.assertTrue(await manager.async_delete_profile("home"))
        self.assertEqual(manager.inbox_count(), 0)
        self.assertNotIn("home", storage.get("notification_runtime", "dismissed", {}))
        self.assertNotIn("home", storage.get("notification_runtime", "snoozed", {}))
        self.assertNotIn("home", storage.get("notification_runtime", "cooldowns", {}))

    async def test_concurrent_delivery_respects_cooldown_lock(self) -> None:
        storage = _MemoryStorage()
        services = _SlowNotifyServices()
        hass = SimpleNamespace(states={}, services=services, config=SimpleNamespace(language="en"))
        manager = MOD["notifications"].NodaliaNotificationManager(hass, storage)
        profile = MOD["notification_engine"].normalize_profile(
            {
                "enabled": True,
                "notify": {
                    "enabled": True,
                    "entities": ["notify.phone"],
                    "min_severity": "info",
                    "cooldown_minutes": 30,
                    "group_similar": True,
                },
            }
        )
        alert_a = {"id": "door:binary_sensor.a", "kind": "door", "title": "Door A", "message": "Open A", "severity": "warning", "mobile": "auto"}
        alert_b = {"id": "door:binary_sensor.b", "kind": "door", "title": "Door B", "message": "Open B", "severity": "warning", "mobile": "auto"}

        results = await asyncio.gather(
            manager._async_deliver_if_allowed("default", profile, alert_a),
            manager._async_deliver_if_allowed("default", profile, alert_b),
        )
        self.assertEqual(sum(results), 1)
        self.assertEqual(len(services.calls), 1)

    def test_template_values_tolerates_missing_last_changed_and_bounds_attributes(self) -> None:
        storage = _MemoryStorage()
        huge_state = SimpleNamespace(
            state="on",
            attributes={"friendly_name": "Sensor", "blob": "x" * 10000},
            last_changed=None,
        )
        hass = SimpleNamespace(
            states={"sensor.big": huge_state},
            services=_SlowNotifyServices(),
            config=SimpleNamespace(language="en"),
        )
        manager = MOD["notifications"].NodaliaNotificationManager(hass, storage)
        values = manager._template_values(MOD["notification_engine"].normalize_profile({}), "sensor.big")
        self.assertEqual(values["source"], "Sensor")
        self.assertEqual(len(values["blob"]), MOD["notification_engine"].MAX_MESSAGE_LENGTH)

    async def test_concurrent_snoozes_and_invalid_timezone_fallback(self) -> None:
        storage = _MemoryStorage()
        hass = SimpleNamespace(
            states={
                "climate.one": SimpleNamespace(state="heat", attributes={}),
                "binary_sensor.door": SimpleNamespace(state="on", attributes={"friendly_name": "Door"}),
            },
            services=_SlowNotifyServices(),
            config=SimpleNamespace(time_zone="Invalid/Zone_Name", language="en"),
        )
        manager = MOD["notifications"].NodaliaNotificationManager(hass, storage)
        await manager.async_set_profile("home", {"enabled": True})
        caps = MOD["capabilities"].NodaliaCapabilities(hass, storage, manager)

        until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        await asyncio.gather(
            caps.snooze("HOME", "  door:binary_sensor.a  ", until),
            caps.snooze("home", "door:binary_sensor.b", until),
        )
        self.assertTrue(manager.is_snoozed("home", "door:binary_sensor.a"))
        self.assertTrue(manager.is_snoozed("home", "door:binary_sensor.b"))

        preview = caps.preview_notifications({"enabled": True, "entities": {"door": ["binary_sensor.door"]}}, "HOME")
        self.assertEqual(preview["profile_id"], "home")
        climate_preview = caps.preview_climate("climate.one", {"enabled": True, "slots": []}, "2026-12-15T10:00:00Z")
        self.assertTrue(climate_preview["dry_run"])

    async def test_climate_set_schedule_tolerates_non_dict_input_and_counts_health(self) -> None:
        storage = _MemoryStorage()
        hass = SimpleNamespace(states={}, services=_SlowNotifyServices())
        manager = MOD["climate"].NodaliaClimateManager(hass, storage)
        saved = await manager.async_set_schedule("climate.salon", 123)
        self.assertEqual(saved["entity_id"], "climate.salon")
        self.assertEqual(manager.health_counters(), {"schedule_count": 1, "override_count": 0})

    def test_profile_sanitizes_unsafe_urls_and_accepts_hhmmss_clocks(self) -> None:
        engine = MOD["notification_engine"]
        climate_engine = MOD["climate_engine"]
        profile = engine.normalize_profile(
            {
                "context": {"quiet_hours": {"enabled": True, "start": "22:30:00", "end": "07:15:30"}},
                "smart": {"door": {"url": "javascript:alert(1)"}},
                "overrides": {"binary_sensor.front": {"url": "/\\evil.example/a"}},
                "custom": [{"id": "c1", "entity": "binary_sensor.front", "url": "/lovelace/ok"}],
                "external_alerts": [{"id": "e1", "url": "https://"}],
            }
        )
        self.assertEqual(profile["context"]["quiet_hours"]["start"], "22:30")
        self.assertEqual(profile["context"]["quiet_hours"]["end"], "07:15")
        self.assertEqual(profile["smart"]["door"]["url"], "")
        self.assertEqual(profile["overrides"]["binary_sensor.front"]["url"], "")
        self.assertEqual(profile["custom"][0]["url"], "/lovelace/ok")
        self.assertEqual(profile["external_alerts"][0]["url"], "")
        self.assertEqual(climate_engine.parse_clock("07:30:00"), 450)
        self.assertIsNone(climate_engine.parse_clock("07:30:99"))

    async def test_per_profile_locks_concurrent_targets_and_forecast_rerun(self) -> None:
        storage = _MemoryStorage()
        events: list[str] = []
        started_both = asyncio.Event()
        in_flight = 0

        class _ConcurrentServices:
            def has_service(self, domain: str, _service: str) -> bool:
                return domain == "notify"

            async def async_call(self, domain: str, service: str, data: dict, **kwargs):
                nonlocal in_flight
                target = (kwargs.get("target") or {}).get("entity_id", [service])[0]
                in_flight += 1
                if in_flight == 2:
                    started_both.set()
                await asyncio.wait_for(started_both.wait(), timeout=1.0)
                events.append(target)

        hass = SimpleNamespace(states={}, services=_ConcurrentServices(), config=SimpleNamespace(language="en"))
        manager = MOD["notifications"].NodaliaNotificationManager(hass, storage)
        profile = MOD["notification_engine"].normalize_profile(
            {
                "enabled": True,
                "notify": {"enabled": True, "entities": ["notify.phone_a", "notify.phone_b"], "min_severity": "info"},
            }
        )
        delivered = await manager._async_send(
            profile,
            {"id": "door:1", "kind": "door", "title": "Door", "message": "Open", "severity": "warning", "mobile": "auto"},
        )
        self.assertEqual(delivered, 2)
        self.assertEqual(set(events), {"notify.phone_a", "notify.phone_b"})

    def test_normalize_session_rejects_non_json_serializable_values(self) -> None:
        with self.assertRaises(ValueError):
            MOD["capabilities"].normalize_session({"bad": object()})

    async def test_storage_async_load_normalizes_corrupted_notification_runtime_subkeys(self) -> None:
        class _FakeStore:
            def __init__(self, *_args):
                pass

            async def async_load(self):
                return {"notification_runtime": {"dismissed": {"default": ["a"]}, "inbox": "corrupted"}}

        orig_store = MOD["storage"].Store
        MOD["storage"].Store = _FakeStore
        try:
            store = MOD["storage"].NodaliaStorage(SimpleNamespace())
            await store.async_load()
            self.assertEqual(store.get("notification_runtime", "dismissed"), {"default": ["a"]})
            self.assertEqual(store.get("notification_runtime", "inbox"), {})
            self.assertEqual(store.get("notification_runtime", "snoozed"), {})
            self.assertEqual(store.get("notification_runtime", "cooldowns"), {})
        finally:
            MOD["storage"].Store = orig_store


if __name__ == "__main__":
    unittest.main()
