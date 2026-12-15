"""Persistent background notification runtime for Nodalia."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import json
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_NOTIFICATION_PROFILE,
    MAX_NOTIFICATION_INBOX,
    MAX_NOTIFICATION_PROFILES,
    MAX_NOTIFICATION_WATCHED_ENTITIES,
)
from .notification_engine import (
    MAX_MESSAGE_LENGTH,
    _safe_url,
    cooldown_identity,
    delivery_allowed,
    evaluate_transition,
    evaluate_forecasts,
    is_within_quiet_hours,
    normalize_profile,
    passes_presence_context,
    referenced_template_tokens,
    render_template,
    resolve_alert_url,
    watched_entities,
)
from .storage import NodaliaStorage

_LOGGER = logging.getLogger(__name__)
NOTIFY_SEND_TIMEOUT_SECONDS = 15.0


class NodaliaNotificationManager:
    """Own notification profiles and indexed Home Assistant listeners."""

    def __init__(self, hass: HomeAssistant, storage: NodaliaStorage) -> None:
        self.hass = hass
        self.storage = storage
        self._profiles: dict[str, dict[str, Any]] = {}
        self._profiles_by_entity: dict[str, set[str]] = {}
        self._watched_count_by_profile: dict[str, int] = {}
        self._template_tokens_by_profile: dict[str, set[str]] = {}
        self._unsub_state_listener: Callable[[], None] | None = None
        self._unsub_forecast: Callable[[], None] | None = None
        self._forecast_lock = asyncio.Lock()
        self._forecast_rerun_requested = False
        self._delivery_locks: dict[str, asyncio.Lock] = {}
        self._forecast_task: asyncio.Task | None = None
        self._started = False

    def _delivery_lock_for(self, profile_id: str) -> asyncio.Lock:
        lock = self._delivery_locks.get(profile_id)
        if lock is None:
            lock = asyncio.Lock()
            self._delivery_locks[profile_id] = lock
        return lock

    def _read_runtime(self, key: str, default: Any) -> Any:
        reader = getattr(self.storage, "get_readonly", self.storage.get)
        return reader("notification_runtime", key, default)

    async def async_start(self) -> None:
        """Load profiles and start their shared indexed listener."""
        raw_profiles = self.storage.get_section("notifications")
        profiles: dict[str, dict[str, Any]] = {}
        watched: set[str] = set()
        for profile_id, value in raw_profiles.items():
            normalized_id = self._normalize_profile_id(profile_id)
            if not normalized_id or len(profiles) >= MAX_NOTIFICATION_PROFILES:
                continue
            profile = normalize_profile(value)
            candidate_watched = watched | watched_entities(profile)
            if len(candidate_watched) > MAX_NOTIFICATION_WATCHED_ENTITIES:
                _LOGGER.warning(
                    "Nodalia skipped notification profile %s because the combined entity limit is %s",
                    normalized_id,
                    MAX_NOTIFICATION_WATCHED_ENTITIES,
                )
                continue
            profiles[normalized_id] = profile
            watched = candidate_watched
        self._profiles = profiles
        self._started = True
        self._rebuild_listener()
        self._unsub_forecast = async_track_time_interval(self.hass, self._async_forecast_tick, timedelta(minutes=15))

    async def async_stop(self) -> None:
        """Detach listeners and flush runtime state."""
        if self._unsub_state_listener is not None:
            self._unsub_state_listener()
            self._unsub_state_listener = None
        self._started = False
        if self._unsub_forecast is not None:
            self._unsub_forecast()
            self._unsub_forecast = None
        if self._forecast_task is not None:
            self._forecast_task.cancel()
            try:
                await self._forecast_task
            except asyncio.CancelledError:
                pass
            self._forecast_task = None
        self._profiles_by_entity.clear()
        await self.storage.async_flush()

    def profile_ids(self) -> list[str]:
        return sorted(self._profiles)

    def profile_enabled(self, profile_id: str) -> bool:
        profile = self._profiles.get(self._normalize_profile_id(profile_id))
        return profile.get("enabled") is True if profile is not None else False

    def get_profile(self, profile_id: str = DEFAULT_NOTIFICATION_PROFILE) -> dict[str, Any] | None:
        profile = self._profiles.get(self._normalize_profile_id(profile_id))
        return deepcopy(profile) if profile is not None else None

    async def async_set_profile(self, profile_id: str, raw_profile: Any) -> dict[str, Any]:
        """Validate, persist and activate one notification profile."""
        normalized_id = self._normalize_profile_id(profile_id)
        if not normalized_id:
            raise ValueError("Invalid profile id")
        if normalized_id not in self._profiles and len(self._profiles) >= MAX_NOTIFICATION_PROFILES:
            raise ValueError(f"At most {MAX_NOTIFICATION_PROFILES} notification profiles are supported")
        profile = normalize_profile(raw_profile)
        candidate_profiles = dict(self._profiles)
        candidate_profiles[normalized_id] = profile
        combined_watched = set().union(
            *(watched_entities(candidate) for candidate in candidate_profiles.values())
        )
        if len(combined_watched) > MAX_NOTIFICATION_WATCHED_ENTITIES:
            raise ValueError(
                f"Notification profiles watch {len(combined_watched)} entities; "
                f"combined maximum is {MAX_NOTIFICATION_WATCHED_ENTITIES}"
            )
        if self._profiles.get(normalized_id) == profile:
            return deepcopy(profile)
        self._profiles[normalized_id] = profile
        await self.storage.async_set("notifications", normalized_id, profile)
        self._rebuild_listener()
        self._queue_forecast_refresh()
        return deepcopy(profile)

    async def async_delete_profile(self, profile_id: str) -> bool:
        normalized_id = self._normalize_profile_id(profile_id)
        if normalized_id not in self._profiles:
            return False
        del self._profiles[normalized_id]
        self._delivery_locks.pop(normalized_id, None)
        deleted = await self.storage.async_delete("notifications", normalized_id)
        self._cleanup_profile_runtime(normalized_id)
        self._rebuild_listener()
        return deleted

    def _cleanup_profile_runtime(self, profile_id: str) -> None:
        """Remove orphaned runtime rows when a notification profile is deleted."""
        for key in ("dismissed", "inbox", "cooldowns", "snoozed"):
            readonly = self._read_runtime(key, {})
            if not isinstance(readonly, dict) or profile_id not in readonly:
                continue
            mutable = self.storage.get("notification_runtime", key, {})
            if isinstance(mutable, dict) and profile_id in mutable:
                del mutable[profile_id]
                self.storage.set_delayed("notification_runtime", key, mutable)

    async def async_dismiss(self, profile_id: str, alert_id: str) -> None:
        """Share dismissals between all dashboards without a helper entity."""
        profile = self._normalize_profile_id(profile_id)
        identity = str(alert_id or "").strip()[:240]
        if not profile or not identity:
            raise ValueError("Profile and alert id are required")
        if profile != DEFAULT_NOTIFICATION_PROFILE and profile not in self._profiles:
            raise ValueError("Notification profile not found")
        dismissed_root = self.storage.get("notification_runtime", "dismissed", {})
        if not isinstance(dismissed_root, dict):
            dismissed_root = {}
        rows = dismissed_root.get(profile, [])
        normalized_rows = [str(value) for value in rows if str(value).strip()] if isinstance(rows, list) else []
        normalized_rows = [value for value in normalized_rows if value != identity]
        normalized_rows.append(identity)
        dismissed_root[profile] = normalized_rows[-250:]
        self.storage.set_delayed("notification_runtime", "dismissed", dismissed_root)
        self._mark_inbox_dismissed(profile, identity)

    def dismissed(self, profile_id: str) -> list[str]:
        root = self._read_runtime("dismissed", {})
        rows = root.get(self._normalize_profile_id(profile_id), []) if isinstance(root, dict) else []
        return [str(value) for value in rows] if isinstance(rows, list) else []

    def _is_dismissed(self, profile_id: str, alert_id: str) -> bool:
        if not alert_id:
            return False
        root = self._read_runtime("dismissed", {})
        rows = root.get(self._normalize_profile_id(profile_id), []) if isinstance(root, dict) else []
        return isinstance(rows, list) and alert_id in rows

    def list_inbox(self, profile_id: str = DEFAULT_NOTIFICATION_PROFILE) -> list[dict[str, Any]]:
        """Return the stored inbox for one profile, newest entry first."""
        rows = self._inbox_rows_readonly(self._normalize_profile_id(profile_id))
        return [deepcopy(row) for row in rows[:MAX_NOTIFICATION_INBOX]]

    def _inbox_has_id(self, profile_id: str, alert_id: str) -> bool:
        rows = self._inbox_rows_readonly(self._normalize_profile_id(profile_id))
        return any(row.get("id") == alert_id for row in rows[:MAX_NOTIFICATION_INBOX])

    async def async_append_inbox(self, profile_id: str, alert: dict[str, Any]) -> dict[str, Any]:
        """Record one delivered alert so dashboards can render history."""
        profile = self._normalize_profile_id(profile_id)
        entry = self._inbox_entry(profile, alert)
        root = self._inbox_root()
        rows = [row for row in self._inbox_rows_from(root, profile) if row.get("id") != entry["id"]]
        root[profile] = [entry, *rows][:MAX_NOTIFICATION_INBOX]
        self.storage.set_delayed("notification_runtime", "inbox", root)
        return deepcopy(entry)

    async def async_clear_inbox(self, profile_id: str) -> int:
        """Drop every stored inbox entry for one profile."""
        profile = self._normalize_profile_id(profile_id)
        root = self._inbox_root()
        cleared = len(self._inbox_rows_from(root, profile))
        if cleared:
            root[profile] = []
            self.storage.set_delayed("notification_runtime", "inbox", root)
        return cleared

    def inbox_count(self) -> int:
        """Return the total number of stored inbox entries across profiles."""
        root = self._read_runtime("inbox", {})
        if not isinstance(root, dict):
            return 0
        return sum(len(rows) for rows in root.values() if isinstance(rows, list))

    def _inbox_root(self) -> dict[str, Any]:
        root = self.storage.get("notification_runtime", "inbox", {})
        return root if isinstance(root, dict) else {}

    def _inbox_rows_readonly(self, profile_id: str) -> list[dict[str, Any]]:
        root = self._read_runtime("inbox", {})
        return self._inbox_rows_from(root, profile_id) if isinstance(root, dict) else []

    @staticmethod
    def _inbox_rows_from(root: dict[str, Any], profile_id: str) -> list[dict[str, Any]]:
        rows = root.get(profile_id, [])
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]

    def _inbox_rows(self, profile_id: str) -> list[dict[str, Any]]:
        return self._inbox_rows_from(self._inbox_root(), profile_id)

    def _inbox_entry(self, profile_id: str, alert: dict[str, Any]) -> dict[str, Any]:
        identity = str(alert.get("id") or "").strip()[:240]
        entry: dict[str, Any] = {
            "id": identity,
            "kind": str(alert.get("kind") or "")[:64],
            "title": str(alert.get("title") or "")[:160],
            "message": str(alert.get("message") or "")[:2000],
            "severity": str(alert.get("severity") or "info")[:32],
            "entity_id": str(alert.get("entity_id") or "")[:255],
            "created": dt_util.utcnow().isoformat(),
            "dismissed": self._is_dismissed(profile_id, identity),
        }
        if isinstance(alert.get("measurements"), dict):
            entry["measurements"] = deepcopy(alert["measurements"])
        if alert.get("forecast_at"):
            entry["forecast_at"] = alert["forecast_at"]
        url = str(alert.get("url") or "").strip()[:2048]
        if url:
            entry["url"] = url
        return entry

    def _mark_inbox_dismissed(self, profile_id: str, alert_id: str) -> None:
        readonly_rows = self._inbox_rows_readonly(profile_id)
        if not any(row.get("id") == alert_id and row.get("dismissed") is not True for row in readonly_rows):
            return
        root = self._inbox_root()
        rows = self._inbox_rows_from(root, profile_id)
        root[profile_id] = [
            {**row, "dismissed": True} if row.get("id") == alert_id else row for row in rows
        ]
        self.storage.set_delayed("notification_runtime", "inbox", root)

    async def async_send_test(
        self,
        profile_id: str = DEFAULT_NOTIFICATION_PROFILE,
        title: str = "Nodalia",
        message: str = "Background notifications are ready.",
    ) -> int:
        normalized_id = self._normalize_profile_id(profile_id)
        profile = self._profiles.get(normalized_id)
        if profile is None:
            raise ValueError("Notification profile not found")
        alert = {
            "id": "test:nodalia",
            "kind": "test",
            "entity_id": "",
            "title": str(title or "Nodalia")[:160],
            "message": str(message or "Background notifications are ready.")[:2000],
            "severity": "info",
            "mobile": "push",
        }
        delivered = await self._async_send(profile, alert)
        if delivered:
            await self.async_append_inbox(normalized_id, alert)
        return delivered

    async def async_send_external(self, profile_id: str, alert_id: str) -> int:
        """Deliver one administrator-configured external alert by id."""
        normalized_id = self._normalize_profile_id(profile_id)
        profile = self._profiles.get(normalized_id)
        if profile is None:
            raise ValueError("Notification profile not found")
        identity = str(alert_id or "").strip()
        configured = next(
            (
                row
                for row in profile.get("external_alerts", [])
                if isinstance(row, dict) and str(row.get("id") or "") == identity
            ),
            None,
        )
        if configured is None:
            raise ValueError("External alert not found in the notification profile")
        entity_id = str(configured.get("entity") or "")
        values = self._template_values(profile, entity_id)
        alert = {
            "id": f"external:{identity}",
            "kind": str(configured.get("type") or "external_alert"),
            "entity_id": entity_id,
            "title": self._render(configured.get("title"), values),
            "message": self._render(configured.get("message"), values),
            "severity": str(configured.get("severity") or "info"),
            "mobile": str(configured.get("mobile") or "auto"),
            "url": resolve_alert_url(configured),
            "action_label": str(configured.get("action_label") or ""),
        }
        return await self._async_deliver_if_allowed(normalized_id, profile, alert)

    def health_counters(self) -> dict[str, int]:
        """Return lightweight counters for status polling without rescanning templates."""
        return {
            "profile_count": len(self._profiles),
            "inbox_count": self.inbox_count(),
        }

    def diagnostics(self) -> dict[str, Any]:
        return {
            "profile_count": len(self._profiles),
            "watched_entity_count": len(self._profiles_by_entity),
            "inbox_count": self.inbox_count(),
            "profiles": {
                profile_id: {
                    "enabled": profile.get("enabled") is True,
                    "watched_entity_count": self._watched_count_by_profile.get(
                        profile_id, len(watched_entities(profile))
                    ),
                    "inbox_count": len(self._inbox_rows_readonly(profile_id)),
                    "target_count": len(profile.get("notify", {}).get("entities", []))
                    + len(profile.get("notify", {}).get("services", [])),
                }
                for profile_id, profile in self._profiles.items()
            },
        }

    def _normalize_profile_id(self, value: Any) -> str:
        raw = str(value or DEFAULT_NOTIFICATION_PROFILE).strip().lower()
        normalized = "".join(char if char.isalnum() or char in {"_", "-"} else "_" for char in raw)
        return normalized.strip("_")[:64]

    def _rebuild_listener(self) -> None:
        if self._unsub_state_listener is not None:
            self._unsub_state_listener()
            self._unsub_state_listener = None
        by_entity: dict[str, set[str]] = {}
        watched_counts: dict[str, int] = {}
        template_tokens: dict[str, set[str]] = {}
        for profile_id, profile in self._profiles.items():
            watched = watched_entities(profile)
            watched_counts[profile_id] = len(watched)
            template_tokens[profile_id] = referenced_template_tokens(profile)
            for entity_id in watched:
                by_entity.setdefault(entity_id, set()).add(profile_id)
        self._profiles_by_entity = by_entity
        self._watched_count_by_profile = watched_counts
        self._template_tokens_by_profile = template_tokens
        if by_entity:
            self._unsub_state_listener = async_track_state_change_event(
                self.hass,
                sorted(by_entity),
                self._async_state_changed,
            )

    async def _async_state_changed(self, event: Event) -> None:
        entity_id = str(event.data.get("entity_id") or "")
        if not entity_id:
            return
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        for profile_id in tuple(self._profiles_by_entity.get(entity_id, ())):
            profile = self._profiles.get(profile_id)
            if profile is None:
                continue
            self._clear_dismissals_for_entity(profile_id, profile, entity_id)
            alerts = evaluate_transition(
                profile,
                entity_id,
                getattr(old_state, "state", None),
                getattr(new_state, "state", None),
                getattr(new_state, "attributes", None),
                getattr(old_state, "attributes", None),
                language=(
                    str(profile.get("language") or "").strip()
                    or getattr(self.hass.config, "language", "en")
                ),
                template_values_provider=lambda p=profile, e=entity_id, pid=profile_id: self._template_values(
                    p, e, pid
                ),
            )
            for alert in alerts:
                await self._async_deliver_if_allowed(profile_id, profile, alert)

    def _clear_dismissals_for_entity(
        self,
        profile_id: str,
        profile: dict[str, Any],
        entity_id: str,
    ) -> None:
        """Expire a visual dismissal when its source entity changes again."""
        readonly_root = self._read_runtime("dismissed", {})
        if not isinstance(readonly_root, dict):
            return
        current = readonly_root.get(profile_id, [])
        if not isinstance(current, list) or not current:
            return
        identities = {
            f"{kind}:{entity_id}"
            for kind in (
                "door",
                "window",
                "motion",
                "vacuum",
                "hot",
                "cold",
                "humidity_high",
                "humidity_low",
                "battery_low",
                "humidifier_fill_low",
                "humidifier_fill_full",
                "ink_low",
                "rain",
                "outdoor_hot",
                "outdoor_cold",
                "media_absence",
            )
        }
        for row in profile.get("custom", []):
            if isinstance(row, dict) and row.get("entity") == entity_id:
                identities.add(f"custom:{row.get('id')}")
        filtered = [
            value
            for value in current
            if str(value) not in identities
            and not any(str(value).startswith(identity + ":") for identity in identities)
        ]
        if len(filtered) == len(current):
            return
        root = self.storage.get("notification_runtime", "dismissed", {})
        if not isinstance(root, dict):
            return
        root[profile_id] = filtered
        self.storage.set_delayed("notification_runtime", "dismissed", root)

    async def _async_deliver_if_allowed(
        self,
        profile_id: str,
        profile: dict[str, Any],
        alert: dict[str, Any],
    ) -> int:
        async with self._delivery_lock_for(profile_id):
            alert_id = str(alert.get("id") or "")
            if self.is_snoozed(profile_id, alert_id):
                return 0
            if not delivery_allowed(profile, alert):
                return 0
            now = dt_util.now()
            if is_within_quiet_hours(profile, now):
                quiet = profile.get("context", {}).get("quiet_hours", {})
                if alert.get("severity") != "critical" or quiet.get("allow_critical") is not True:
                    return 0
            context = profile.get("context", {})
            presence_entity = str(context.get("presence_entity") or "")
            presence_state = self.hass.states.get(presence_entity) if presence_entity else None
            if presence_entity and not passes_presence_context(profile, getattr(presence_state, "state", None)):
                return 0
            if self._is_dismissed(profile_id, alert_id):
                return 0

            notify = profile.get("notify", {})
            identity = cooldown_identity(profile, alert)
            cooldown_seconds = float(notify.get("cooldown_minutes") or 0) * 60
            readonly_cooldowns = self._read_runtime("cooldowns", {})
            readonly_profile_cooldowns = (
                readonly_cooldowns.get(profile_id, {}) if isinstance(readonly_cooldowns, dict) else {}
            )
            now_timestamp = dt_util.utcnow().timestamp()
            last_timestamp = (
                float(readonly_profile_cooldowns.get(identity) or 0)
                if isinstance(readonly_profile_cooldowns, dict)
                else 0.0
            )
            if cooldown_seconds > 0 and now_timestamp - last_timestamp < cooldown_seconds:
                return 0

            delivered = await self._async_send(profile, alert)
            if delivered:
                cooldown_root = self.storage.get("notification_runtime", "cooldowns", {})
                if not isinstance(cooldown_root, dict):
                    cooldown_root = {}
                profile_cooldowns = cooldown_root.get(profile_id, {})
                if not isinstance(profile_cooldowns, dict):
                    profile_cooldowns = {}
                profile_cooldowns[identity] = now_timestamp
                cutoff = now_timestamp - max(cooldown_seconds * 4, 86400)
                profile_cooldowns = {
                    key: timestamp
                    for key, timestamp in profile_cooldowns.items()
                    if float(timestamp or 0) >= cutoff
                }
                cooldown_root[profile_id] = profile_cooldowns
                self.storage.set_delayed("notification_runtime", "cooldowns", cooldown_root)
                await self.async_append_inbox(profile_id, alert)
            return delivered

    async def _async_send(self, profile: dict[str, Any], alert: dict[str, Any]) -> int:
        notify = profile.get("notify", {})
        title = str(alert.get("title") or "Nodalia")[:160]
        message = str(alert.get("message") or "")[:2000]
        if not message:
            return 0
        # Legacy notify.<service> accepts optional data; notify.send_message does not.
        legacy_payload: dict[str, Any] = {"title": title, "message": message}
        entity_payload: dict[str, Any] = {"title": title, "message": message}
        notification_data: dict[str, Any] = {}
        alert_id = str(alert.get("id") or "").strip()[:240]
        if alert_id:
            notification_data["tag"] = f"nodalia:{alert_id}"
        url = str(alert.get("url") or "").strip()[:2048]
        if _safe_url(url):
            notification_data["url"] = url
            notification_data["clickAction"] = url
            action_label = str(alert.get("action_label") or "").strip()[:100]
            if action_label:
                notification_data["actions"] = [{"action": "URI", "title": action_label, "uri": url}]
        if alert.get("severity") == "critical" and notify.get("critical_alerts") is True:
            notification_data.update({
                "ttl": 0,
                "priority": "high",
                "push": {"sound": {"name": "default", "critical": 1, "volume": 1.0}},
            })
        if notification_data:
            legacy_payload["data"] = notification_data

        modern_targets = []
        for entity_id in notify.get("entities", []):
            target = str(entity_id or "").strip()
            if target.startswith("notify.") and target not in modern_targets:
                modern_targets.append(target)

        service_targets: list[tuple[str, str]] = []
        seen_services: set[str] = set()
        for service_name in notify.get("services", []):
            service = str(service_name or "").strip().lower()
            if not service.startswith("notify.") or service in seen_services:
                continue
            seen_services.add(service)
            service_part = service.split(".", 1)[1]
            if self.hass.services.has_service("notify", service_part):
                service_targets.append((service, service_part))

        async def _send_modern(target: str) -> int:
            try:
                await asyncio.wait_for(
                    self.hass.services.async_call(
                        "notify",
                        "send_message",
                        entity_payload,
                        blocking=True,
                        target={"entity_id": [target]},
                    ),
                    timeout=NOTIFY_SEND_TIMEOUT_SECONDS,
                )
                return 1
            except Exception as err:  # noqa: BLE001 - notify platforms raise mixed errors
                _LOGGER.warning("Nodalia notification target %s failed: %s", target, err)
                return 0

        async def _send_legacy(service: str, service_part: str) -> int:
            try:
                await asyncio.wait_for(
                    self.hass.services.async_call(
                        "notify",
                        service_part,
                        legacy_payload,
                        blocking=True,
                    ),
                    timeout=NOTIFY_SEND_TIMEOUT_SECONDS,
                )
                return 1
            except Exception as err:  # noqa: BLE001 - notify platforms raise mixed errors
                _LOGGER.warning("Nodalia notification service %s failed: %s", service, err)
                return 0

        tasks = []
        if modern_targets and self.hass.services.has_service("notify", "send_message"):
            tasks.extend(_send_modern(target) for target in modern_targets)
        tasks.extend(_send_legacy(service, service_part) for service, service_part in service_targets)
        if not tasks:
            return 0
        results = await asyncio.gather(*tasks)
        return sum(results)

    def _template_values(
        self,
        profile: dict[str, Any],
        source_entity_id: str,
        profile_id: str | None = None,
    ) -> dict[str, str]:
        """Resolve the card's bounded, non-executable placeholder language."""
        values: dict[str, str] = {}
        source = self.hass.states.get(source_entity_id)
        if source is not None:
            for key, value in source.attributes.items():
                if isinstance(key, str) and len(key) <= 128:
                    values[key] = self._stringify_template_value(value)
            values["source"] = str(source.attributes.get("friendly_name") or source_entity_id)
            values["state"] = str(source.state or "")
            last_changed = getattr(source, "last_changed", None)
            if last_changed is not None:
                as_local = getattr(dt_util, "as_local", None)
                local_dt = as_local(last_changed) if callable(as_local) else last_changed.astimezone()
                values["time"] = local_dt.strftime("%H:%M")

        tokens = (
            self._template_tokens_by_profile.get(profile_id)
            if profile_id is not None and profile_id in self._template_tokens_by_profile
            else referenced_template_tokens(profile)
        )
        for token in tokens:
            entity_id, separator, attribute = token.rpartition(".")
            if not separator or "." not in entity_id:
                entity_id, attribute = token, ""
            state = self.hass.states.get(entity_id)
            if state is None:
                values[token] = ""
                continue
            if attribute == "state":
                raw: Any = state.state
            elif attribute:
                raw = state.attributes.get(attribute)
            else:
                domain = entity_id.split(".", 1)[0]
                if domain == "media_player":
                    raw = state.attributes.get("friendly_name") or entity_id
                elif domain == "calendar":
                    raw = (
                        state.attributes.get("message")
                        or state.attributes.get("summary")
                        or state.attributes.get("friendly_name")
                        or state.state
                    )
                else:
                    raw = state.state
                    unit = str(state.attributes.get("unit_of_measurement") or "")
                    if unit:
                        raw = f"{raw}{unit}"
            values[token] = self._stringify_template_value(raw)
        return values

    @staticmethod
    def _render(template: Any, values: dict[str, str]) -> str:
        return render_template(str(template or ""), values)

    @staticmethod
    def _stringify_template_value(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            try:
                return json.dumps(value, ensure_ascii=False, separators=(",", ":"))[:MAX_MESSAGE_LENGTH]
            except (TypeError, ValueError):
                return str(value)[:MAX_MESSAGE_LENGTH]
        return str(value)[:MAX_MESSAGE_LENGTH]


    def is_snoozed(self, profile_id: str, alert_id: str) -> bool:
        normalized_profile = self._normalize_profile_id(profile_id)
        normalized_alert = str(alert_id or "").strip()
        if not normalized_profile or not normalized_alert:
            return False
        root = self._read_runtime("snoozed", {})
        rows = root.get(normalized_profile, {}) if isinstance(root, dict) else {}
        until = rows.get(normalized_alert) if isinstance(rows, dict) else None
        return isinstance(until, (int, float)) and until > dt_util.utcnow().timestamp()

    def _queue_forecast_refresh(self) -> None:
        if not self._started:
            return
        if self._forecast_task is None or self._forecast_task.done():
            self._forecast_rerun_requested = False
            self._forecast_task = self.hass.async_create_task(self._async_forecast_tick())
        else:
            self._forecast_rerun_requested = True

    async def _async_forecast_tick(self, _now=None) -> None:
        if not self._started or self._forecast_lock.locked():
            return
        async with self._forecast_lock:
            while self._started:
                self._forecast_rerun_requested = False
                entities = {entity_id for profile in self._profiles.values() if profile.get("enabled") for entity_id in profile.get("entities", {}).get("weather", [])}
                for entity_id in sorted(entities):
                    state = self.hass.states.get(entity_id)
                    if state is None or not self._started:
                        continue
                    try:
                        features = int(state.attributes.get("supported_features") or 0)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    forecast_type = "hourly" if features & 2 else "daily" if features & 1 else "twice_daily" if features & 4 else ""
                    if not forecast_type:
                        continue
                    try:
                        response = await asyncio.wait_for(self.hass.services.async_call("weather", "get_forecasts", {"entity_id": entity_id, "type": forecast_type}, blocking=True, return_response=True), timeout=15)
                    except Exception as err:
                        _LOGGER.debug("Nodalia weather forecast unavailable for %s: %s", entity_id, type(err).__name__)
                        continue
                    if not self._started or not isinstance(response, dict):
                        continue
                    entity_response = response.get(entity_id)
                    forecast = entity_response.get("forecast", []) if isinstance(entity_response, dict) else []
                    for profile_id, profile in tuple(self._profiles.items()):
                        if not profile.get("enabled") or entity_id not in profile.get("entities", {}).get("weather", []):
                            continue
                        current_state = self.hass.states.get(entity_id)
                        if current_state is None:
                            continue
                        alerts = evaluate_forecasts(profile, entity_id, forecast, current_state.attributes, dt_util.now(), self._template_values(profile, entity_id, profile_id), str(profile.get("language") or getattr(self.hass.config, "language", "en")))
                        for alert in alerts:
                            if self._inbox_has_id(profile_id, alert["id"]):
                                continue
                            await self._async_deliver_if_allowed(profile_id, profile, alert)
                if not self._forecast_rerun_requested:
                    break
