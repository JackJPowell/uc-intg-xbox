"""Xbox setup using the framework-managed OAuth flow.

:copyright: (c) 2025 by Meir Miyara.
:license: MPL-2.0, see LICENSE for more details.
"""

import logging
import re
from typing import Any

from ucapi import IntegrationSetupError, RequestUserInput, SetupError, UserDataResponse
from ucapi_framework import (
    BaseSetupFlow,
    OAuthCallbackError,
    OAuthCallbackResult,
    OAuthCallbackSession,
)

from uc_intg_xbox.client import XboxClient
from uc_intg_xbox.config import XboxConfig

_LOG = logging.getLogger(__name__)
DEFAULT_NAME = "Xbox Console"
GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class XboxSetupFlow(BaseSetupFlow[XboxConfig]):
    """Collect app credentials, authorize, then select an account console."""

    async def get_pre_discovery_screen(self) -> RequestUserInput:
        return self.get_manual_entry_form()

    async def handle_pre_discovery_response(self, msg: UserDataResponse):
        values = {
            "name": (msg.input_values.get("name") or "").strip() or DEFAULT_NAME,
            "liveid": _no_spaces(msg.input_values.get("liveid")),
            "client_id": _no_spaces(msg.input_values.get("client_id")),
            "client_secret": (msg.input_values.get("client_secret") or "").strip(),
        }
        if not GUID.fullmatch(values["client_id"]):
            return self.get_manual_entry_form(
                "Enter the Application (client) ID from your Azure app's Overview page "
                "(format 00000000-0000-0000-0000-000000000000).", values
            )
        self._pre_discovery_data.update(values)
        # Explicit entry also authorizes ordinary Update, which otherwise bypasses OAuth.
        return await self.enter_oauth()

    def get_manual_entry_form(self, error: str = "", values: dict | None = None) -> RequestUserInput:
        if values is None:
            # Updating an existing console: start from what is saved.
            current = self.selected_config_entry
            values = {
                "name": current.name,
                "liveid": current.liveid,
                "client_id": current.client_id,
                "client_secret": current.client_secret,
            } if current else {}
        return RequestUserInput(
            {"en": "Xbox Configuration"},
            _error_field(error) + [
                {
                    "id": "name",
                    "label": {"en": "Console Name"},
                    "field": {"text": {"value": values.get("name") or DEFAULT_NAME}},
                },
                {
                    "id": "liveid",
                    "label": {"en": "Xbox Live Device ID (Optional)"},
                    "field": {"text": {"value": values.get("liveid", "")}},
                },
                {
                    "id": "client_id",
                    "label": {"en": "Azure App Client ID"},
                    "field": {"text": {"value": values.get("client_id", "")}},
                },
                {
                    "id": "client_secret",
                    "label": {"en": "Azure App Client Secret (Optional)"},
                    "field": {"password": {"value": values.get("client_secret", "")}},
                },
                {
                    "id": "help",
                    "label": {"en": "Instructions"},
                    "field": {
                        "label": {
                            "value": {
                                "en": "Leave the Live Device ID empty to pick your console after signing in. "
                                "To enter it yourself: Xbox Settings > Devices & connections > Remote features.\n\n"
                                "You need an Azure App Registration with Xbox Live API permissions.\n"
                                "Client Secret is optional (required for Web apps, not needed for Mobile/Desktop apps)."
                            }
                        }
                    },
                },
            ],
        )

    def _console_picker(self, consoles: list[dict], error: str = "") -> RequestUserInput:
        return RequestUserInput(
            {"en": "Choose your Xbox"},
            _error_field(error) + [
                {
                    "id": "liveid",
                    "label": {"en": "Console"},
                    "field": {
                        "dropdown": {
                            "value": consoles[0]["id"],
                            "items": [
                                {"id": console["id"], "label": {"en": f"{console['name']} ({console['id']})"}}
                                for console in consoles
                            ],
                        }
                    },
                },
            ],
        )

    async def prepare_oauth(self, selected_config: XboxConfig | None) -> None:
        if self.oauth_reauthorization:
            if selected_config is None:
                raise OAuthCallbackError("Select a configured console to update authorization.")
            self._auth_config = selected_config
        else:
            self._auth_config = XboxConfig(**{
                key: self._pre_discovery_data[key]
                for key in ("name", "liveid", "client_id", "client_secret")
            })
        if not GUID.fullmatch(self._auth_config.client_id):
            raise OAuthCallbackError("Update the console configuration with a valid Azure App Client ID.")

    async def get_oauth_authorization_url(self, session: OAuthCallbackSession) -> str:
        return XboxClient(
            self._auth_config.client_id, self._auth_config.client_secret
        ).generate_auth_url(redirect_uri=session.redirect_uri, state=session.state)

    async def handle_oauth_response(self, result: OAuthCallbackResult) -> tuple[XboxConfig, list[dict] | None]:
        session = self.oauth_session
        if session is None or not result.code:
            raise OAuthCallbackError("Authorization did not complete. Restart sign-in.")
        client = XboxClient(self._auth_config.client_id, self._auth_config.client_secret)
        try:
            tokens = await client.exchange_code(result.code, redirect_uri=session.redirect_uri)
            if not tokens:
                raise OAuthCallbackError("Sign-in returned no tokens. Restart sign-in.")
            try:
                consoles = await client.get_consoles()
            except Exception:  # pylint: disable=broad-exception-caught
                _LOG.warning("Could not list consoles after authorization")
                consoles = None
            self._auth_config.tokens = tokens
            return self._auth_config, consoles
        finally:
            await client.close()

    async def continue_after_oauth(self, oauth_data: tuple[XboxConfig, list[dict] | None]) -> XboxConfig:
        config, consoles = oauth_data
        if self.oauth_reauthorization:
            # Reauthorization must not move an existing entry to another console/account.
            if not consoles or not any(c["id"].lower() == config.liveid.lower() for c in consoles):
                raise OAuthCallbackError("The selected console was not found on this account.")
        elif consoles:
            match = next((c for c in consoles if c["id"].lower() == config.liveid.lower()), None)
            if match:
                config.liveid = match["id"]
            elif not config.liveid and len(consoles) == 1:
                config.liveid = consoles[0]["id"]
        elif not config.liveid:
            raise OAuthCallbackError("No consoles could be found on this account.")
        if config.liveid:
            config.identifier = self._identifier_for(config.liveid)
        return config

    async def get_additional_configuration_screen(self, device_config: XboxConfig, previous_input):
        _, consoles = self.oauth_data
        if consoles and not any(c["id"].lower() == device_config.liveid.lower() for c in consoles):
            error = (
                f"Device ID {device_config.liveid} was not found on this Microsoft account. Choose your console."
                if device_config.liveid else ""
            )
            return self._console_picker(consoles, error)
        return None

    async def handle_additional_configuration_response(self, msg: UserDataResponse):
        config = self.pending_device_config
        _, consoles = self.oauth_data
        liveid = msg.input_values.get("liveid")
        if config is None or not consoles or liveid not in {c["id"] for c in consoles}:
            return SetupError(IntegrationSetupError.NOT_FOUND)
        config.liveid = liveid
        config.identifier = self._identifier_for(liveid)
        return config

    def _identifier_for(self, liveid: str) -> str:
        """Keep the saved identifier (and so the entity IDs) when updating the same console."""
        current = self.selected_config_entry
        if current and current.liveid and current.liveid.lower() == liveid.lower():
            return current.identifier
        return _identifier(liveid)


def _no_spaces(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def _error_field(error: str) -> list[dict]:
    if not error:
        return []
    return [{
        "id": "error",
        "label": {"en": "Error"},
        "field": {"label": {"value": {"en": error}}},
    }]


def _identifier(liveid: str) -> str:
    return f"xbox_{liveid.replace('.', '_')}"
