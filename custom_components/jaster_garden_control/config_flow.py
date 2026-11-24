"""Config flow for the Jaster Garden Control integration."""

from homeassistant import config_entries
from homeassistant.helpers import selector
import voluptuous as vol
from urllib.parse import urlsplit

from .const import DOMAIN


def _settings_schema(defaults: dict[str, str]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                "mqtt_broker_url", default=defaults["mqtt_broker_url"]
            ): selector.TextSelector(),
            vol.Required(
                "canopenrest_url", default=defaults["canopenrest_url"]
            ): selector.TextSelector(),
        }
    )


class GardenCanConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Configure the integration's MQTT broker and CANopen REST API."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        """Collect service URLs."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        errors = {}
        if user_input is not None:
            broker = urlsplit(user_input["mqtt_broker_url"])
            rest = urlsplit(user_input["canopenrest_url"])
            if broker.scheme not in ("mqtt", "mqtts") or not broker.hostname:
                errors["mqtt_broker_url"] = "invalid_mqtt_url"
            if rest.scheme not in ("http", "https") or not rest.netloc:
                errors["canopenrest_url"] = "invalid_rest_url"
            if not errors:
                user_input["canopenrest_url"] = user_input[
                    "canopenrest_url"
                ].rstrip("/")
                return self.async_create_entry(
                    title="Jaster Garden Control",
                    data=user_input,
                )

        schema = _settings_schema(
            {
                "mqtt_broker_url": "mqtt://localhost:1883",
                "canopenrest_url": "http://localhost:8080/canopenrest/api/v1",
            }
        )
        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors
        )

    @staticmethod
    def async_get_options_flow(config_entry):
        """Allow editing the service URLs after setup."""
        return GardenCanOptionsFlow(config_entry)


class GardenCanOptionsFlow(config_entries.OptionsFlow):
    """Update the MQTT and CANopen REST endpoints."""

    def __init__(self, config_entry):
        """Initialize with the existing entry."""
        self.config_entry = config_entry

    async def async_step_init(self, user_input=None):
        defaults = {
            "mqtt_broker_url": "mqtt://localhost:1883",
            "canopenrest_url": "http://localhost:8080/canopenrest/api/v1",
        }
        defaults.update(self.config_entry.data)
        defaults.update(self.config_entry.options)
        errors = {}
        if user_input is not None:
            broker = urlsplit(user_input["mqtt_broker_url"])
            rest = urlsplit(user_input["canopenrest_url"])
            if broker.scheme not in ("mqtt", "mqtts") or not broker.hostname:
                errors["mqtt_broker_url"] = "invalid_mqtt_url"
            if rest.scheme not in ("http", "https") or not rest.netloc:
                errors["canopenrest_url"] = "invalid_rest_url"
            if not errors:
                user_input["canopenrest_url"] = user_input[
                    "canopenrest_url"
                ].rstrip("/")
                return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=_settings_schema(defaults),
            errors=errors,
        )
