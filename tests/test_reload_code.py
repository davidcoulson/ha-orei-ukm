"""orei_ukm.reload_code comes from hot_reload.py: check it is wired in and leaves the entry loaded."""

import sys

from homeassistant.config_entries import ConfigEntryState

from custom_components.orei_ukm.const import DOMAIN

PACKAGE = "custom_components.orei_ukm"


async def test_reload_code_is_wired_in(hass, setup_switch):
    entry = setup_switch
    assert hass.services.has_service(DOMAIN, "reload_code")
    old = sys.modules[PACKAGE]

    await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert sys.modules[PACKAGE] is not old
