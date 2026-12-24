"""OREI HDMI switch (RS-232) integration.

Controls OREI switches such as the UKM-401 4x1 HDMI KVM over their RS-232 port, either
through an Ethernet-to-RS-232 adapter (raw TCP) or a serial port on the Home Assistant host.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.loader import (
    BASE_PRELOAD_PLATFORMS,
    DATA_CUSTOM_COMPONENTS,
    DATA_INTEGRATIONS,
    async_get_custom_components,
)
from homeassistant.util import dt as dt_util

try:
    from homeassistant.helpers.translation import async_invalidate_translations
except ImportError:  # Home Assistant before 2026.11
    from homeassistant.helpers.translation import _async_get_translations_cache

    def async_invalidate_translations(hass: HomeAssistant, integrations: set[str]) -> None:
        """Forget the names read from translations, so the next use reads the files again."""
        data = _async_get_translations_cache(hass).cache_data
        for loaded in data.loaded.values():
            loaded.difference_update(integrations)
        for categories in data.cache.values():
            for components in categories.values():
                for domain in integrations:
                    components.pop(domain, None)


from .client import OreiClient, SerialTransport, TcpTransport
from .const import (
    ATTR_COMMAND,
    ATTR_CONFIG_ENTRY,
    CONF_MODEL,
    CONF_SCAN_INTERVAL,
    CONF_SERIAL_DEVICE,
    CONF_TRANSPORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    SERVICE_SEND_COMMAND,
    TRANSPORT_SERIAL,
    UNREACHABLE_AFTER,
)
from .protocol import DEFAULT_MODEL, MODELS, OreiError, Status

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SELECT, Platform.BINARY_SENSOR, Platform.BUTTON]


@dataclass
class Link:
    """How the last status polls went: the Link sensor reads this, so it can say the serial
    path is dead while the other entities are simply unavailable."""

    last_success: datetime | None = None
    last_reply: str | None = None
    last_error: str | None = None
    failures: int = 0


@dataclass
class OreiData:
    client: OreiClient
    coordinator: DataUpdateCoordinator[Status]
    link: Link = field(default_factory=Link)


type OreiConfigEntry = ConfigEntry[OreiData]


def build_client(data: dict) -> OreiClient:
    model = MODELS[data.get(CONF_MODEL, DEFAULT_MODEL)]
    if data.get(CONF_TRANSPORT) == TRANSPORT_SERIAL:
        transport = SerialTransport(data[CONF_SERIAL_DEVICE], model.baudrate)
    else:
        transport = TcpTransport(data[CONF_HOST], data[CONF_PORT])
    return OreiClient(transport, model)


async def async_setup_entry(hass: HomeAssistant, entry: OreiConfigEntry) -> bool:
    client = build_client(dict(entry.data))
    link = Link()

    # Every poll is the switch's Status command over the whole path (network, adapter, RS-232,
    # switch): a reply proves the path end to end, which is what the Link sensor reports.
    async def _update() -> Status:
        try:
            status = await client.status()
        except OreiError as err:
            link.last_error = str(err)
            link.failures += 1
            if link.failures >= UNREACHABLE_AFTER:
                _set_unreachable(hass, entry, client, True)
            raise UpdateFailed(str(err)) from err
        _set_unreachable(hass, entry, client, False)
        link.last_success = dt_util.utcnow()
        link.last_reply = status.raw
        link.last_error = None
        link.failures = 0
        return status

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        config_entry=entry,
        name=f"{DOMAIN} {client.transport.description}",
        update_method=_update,
        update_interval=timedelta(seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
    )
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        # Setup retries on its own schedule and rebuilds the poll state each time, so raise the
        # issue now rather than waiting for UNREACHABLE_AFTER polls that never accumulate.
        _set_unreachable(hass, entry, client, True)
        raise
    entry.runtime_data = OreiData(client, coordinator, link)
    entry.async_on_unload(entry.add_update_listener(_reload_on_options))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _register_services(hass)
    _register_reload_code(hass)
    _clear_marketplace_restart(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OreiConfigEntry) -> bool:
    _set_unreachable(hass, entry, entry.runtime_data.client, False)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _set_unreachable(hass: HomeAssistant, entry: OreiConfigEntry, client: OreiClient, unreachable: bool) -> None:
    """Show (or clear) the Repairs issue; creating it again for the same id is a no-op update."""
    issue_id = f"unreachable_{entry.entry_id}"
    if unreachable:
        ir.async_create_issue(
            hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.ERROR,
            translation_key="unreachable", translation_placeholders={"host": client.transport.description},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


async def _reload_on_options(hass: HomeAssistant, entry: OreiConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


def _register_services(hass: HomeAssistant) -> None:
    async def send_command(call: ServiceCall) -> ServiceResponse:
        entry = hass.config_entries.async_get_entry(call.data[ATTR_CONFIG_ENTRY])
        if entry is None or entry.domain != DOMAIN or not hasattr(entry, "runtime_data"):
            raise ServiceValidationError("That switch is not set up")
        try:
            reply = await entry.runtime_data.client.command(call.data[ATTR_COMMAND])
        except OreiError as err:
            raise HomeAssistantError(str(err)) from err
        await entry.runtime_data.coordinator.async_request_refresh()
        return {"reply": reply.strip()}

    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_COMMAND,
        send_command,
        schema=vol.Schema({vol.Required(ATTR_CONFIG_ENTRY): cv.string, vol.Required(ATTR_COMMAND): cv.string}),
        supports_response=SupportsResponse.OPTIONAL,
    )


def _import_code(package: str) -> None:
    """Import the new code in the import executor, not the event loop.

    After an unload HA still lists "<domain>.<platform>" as loaded, so it
    would import the new modules in the event loop (and warn about it);
    once they are in sys.modules its own import is a cache hit.
    """
    module = importlib.import_module(package)
    # The new module's list, plus what HA preloads with a package (diagnostics, ...).
    for name in (*module.PLATFORMS, *BASE_PRELOAD_PLATFORMS):
        if importlib.util.find_spec(f"{package}.{name}") is not None:
            importlib.import_module(f"{package}.{name}")


def _forget_code(hass: HomeAssistant, package: str, domain: str) -> None:
    """Drop a package's modules so the next setup imports them from disk again.

    Home Assistant keeps its own copy of each imported integration module
    (hass.data["components"], keyed "<domain>" and "<domain>.<platform>") next to
    sys.modules; both have to go.
    """
    for cache, root in ((sys.modules, package), (hass.data.get("components", {}), domain),
                        (hass.data.get("missing_platforms", {}), domain)):
        for key in [n for n in cache if n == root or n.startswith(root + ".")]:
            del cache[key]
    importlib.invalidate_caches()  # or a file added since the last import may not be found


def _register_reload_code(hass: HomeAssistant) -> None:
    """Dev: orei_ukm.reload_code loads the Python files from disk without a restart."""

    async def _reload_code(call: ServiceCall) -> None:
        hass.data.pop(DATA_CUSTOM_COMPONENTS, None)  # so the next line scans the folder again
        integration = (await async_get_custom_components(hass)).get(DOMAIN)
        if integration is None:
            raise HomeAssistantError(
                f"{DOMAIN} was not reloaded: Home Assistant does not accept the files on disk; "
                "see the log. The running code is unchanged"
            )
        # Disabled and ignored entries are never set up, so they are not ours to reload.
        entries = hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
        for entry in entries:
            if not await hass.config_entries.async_unload(entry.entry_id):
                raise HomeAssistantError(f"{DOMAIN} did not unload; restart Home Assistant instead")
        _forget_code(hass, __name__, DOMAIN)
        # Home Assistant's record lists the files as at startup and caches entity names:
        # replaced in one step (others look it up meanwhile).
        hass.data[DATA_INTEGRATIONS][DOMAIN] = integration
        async_invalidate_translations(hass, {DOMAIN})
        try:
            await hass.async_add_import_executor_job(_import_code, __name__)
        except Exception as err:
            # This handler stays registered, so the action works again once the code is fixed.
            raise HomeAssistantError(f"{DOMAIN} is unloaded: the new code did not load ({err}). "
                                     f"Fix it and call {DOMAIN}.reload_code again") from err
        failed = [e.title for e in entries if not await hass.config_entries.async_setup(e.entry_id)]
        if failed:
            raise HomeAssistantError(f"{DOMAIN} did not set up again for {failed}; see the log")

    async_register_admin_service(hass, DOMAIN, "reload_code", _reload_code)


_CODE_VERSION = json.loads((Path(__file__).parent / "manifest.json").read_text())["version"]


def _clear_marketplace_restart(hass: HomeAssistant) -> None:
    """Drop Marketplace's "restart to finish the update" repairs for Orei UKM.

    Marketplace cannot see reload_code, so they would stay until a restart. Called from
    entry setup, so it uses the new code's version even when the old handler did the reload;
    a repair for any other version still waits.
    """
    for (domain, issue_id), issue in list(ir.async_get(hass).issues.items()):
        if (domain == "marketplace" and issue_id.startswith("restart_required_")
                and issue.issue_domain == DOMAIN
                and issue_id.rsplit("/", 1)[-1].removeprefix("v") == _CODE_VERSION):
            ir.async_delete_issue(hass, domain, issue_id)
