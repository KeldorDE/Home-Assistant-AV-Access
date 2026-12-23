"""Diagnostics support for the AV Access HDMI matrix integration."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST, CONF_URL
from homeassistant.core import HomeAssistant

from . import AVAccessConfigEntry
from .coordinator import AVAccessCoordinator

# Addresses identify the installation and are not needed to debug an issue.
# CONF_URL is no longer configurable but may still be present in older entries.
TO_REDACT = {
    CONF_HOST,
    CONF_URL,
    "configuration_url",
    "gateway",
    "ip_address",
    "netmask",
    "unique_id",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: AVAccessConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    diagnostics: dict[str, Any] = {
        "entry_state": entry.state.value,
        "entry_data": dict(entry.data),
        "entry_options": dict(entry.options),
    }

    # An entry whose matrix never answered has no coordinator, which is just the
    # case somebody downloads the diagnostics for.
    coordinator: AVAccessCoordinator | None = getattr(entry, "runtime_data", None)

    if coordinator is None:
        return async_redact_data(diagnostics, TO_REDACT)

    device_info = asdict(coordinator.device_info)

    if coordinator.device_info.updated_at is not None:
        device_info["updated_at"] = coordinator.device_info.updated_at.isoformat()

    return async_redact_data(
        {
            **diagnostics,
            "last_update_success": coordinator.last_update_success,
            "device_info": device_info,
            "status": coordinator.data,
        },
        TO_REDACT,
    )
