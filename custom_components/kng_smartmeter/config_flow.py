"""Config flow for KNG Smart Meter."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import KngAuthError, KngClient, KngError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

SCHEMA = vol.Schema({vol.Required(CONF_EMAIL): str, vol.Required(CONF_PASSWORD): str})


class KngConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for the portal login and test it."""

    VERSION = 1

    async def _test(self, email: str, password: str) -> tuple[dict[str, str], str]:
        session = async_create_clientsession(
            self.hass, cookie_jar=aiohttp.CookieJar(), auto_cleanup=False
        )
        client = KngClient(session, email, password)
        try:
            await client.login()
            anlagen = await client.open_consumption()
            return {}, ", ".join(a.name for a in anlagen)
        except KngAuthError as err:
            return {"base": "invalid_auth"}, f"{err.step}: {err.detail}"
        except KngError as err:
            trace = " | ".join(client.trace[-6:])
            return {"base": "cannot_connect"}, f"{err.step}: {err.detail} [{trace}]"
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Unexpected error")
            return {"base": "unknown"}, repr(err)
        finally:
            await session.close()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        detail = "-"
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            await self.async_set_unique_id(email.lower())
            self._abort_if_unique_id_configured()
            errors, detail = await self._test(email, user_input[CONF_PASSWORD])
            if not errors:
                return self.async_create_entry(
                    title="KNG Smart Meter",
                    data={CONF_EMAIL: email, CONF_PASSWORD: user_input[CONF_PASSWORD]},
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(SCHEMA, user_input or {}),
            errors=errors,
            description_placeholders={"detail": detail},
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        detail = "-"
        entry = self._get_reauth_entry()
        if user_input is not None:
            errors, detail = await self._test(entry.data[CONF_EMAIL], user_input[CONF_PASSWORD])
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            errors=errors,
            description_placeholders={"detail": detail},
        )
