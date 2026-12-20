"""Exercise integration hooks through the real framework setup dispatcher."""

import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from ucapi import (
    AbortDriverSetup, DriverSetupRequest, IntegrationSetupError,
    RequestUserInput, SetupComplete, SetupError, UserDataResponse,
)
from ucapi_framework import BaseConfigManager, OAuthCallbackOptions, OAuthCallbackResult

from uc_intg_xbox.client import XboxClient
from uc_intg_xbox.config import XboxConfig
from uc_intg_xbox.setup_flow import XboxSetupFlow

CLIENT_ID = "12345678-1234-1234-1234-123456789abc"
CONSOLES = [{"id": "FD.001", "name": "Living room"}, {"id": "FD.002", "name": "Office"}]


class FakeSession:
    """Replace only relay transport; leave framework lifecycle and routing intact."""

    def __init__(self, options):
        self.state = "test-state"
        self.redirect_uri = options.relay_url + "/oauth/callback"
        self.status = "pending"
        self.result = None
        self.start = AsyncMock()
        self.close = AsyncMock()

    def clear(self):
        self.result = None

    def receive(self):
        self.result = OAuthCallbackResult(self.state, code="authorization-code")
        self.status = "received"


class OAuthSetupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = BaseConfigManager(self.temp.name, config_class=XboxConfig)
        self.driver = SimpleNamespace(
            oauth_callbacks=OAuthCallbackOptions(), _shutting_down=False,
            _oauth_setup_flow=None,
        )
        self.flow = XboxSetupFlow(self.config, driver=self.driver)
        self.flow._await_setup_completion = AsyncMock()
        self.session_patch = patch("ucapi_framework.setup.OAuthCallbackSession", FakeSession)
        self.session_patch.start()
        self.addCleanup(self.session_patch.stop)
        self.client_patch = patch("uc_intg_xbox.setup_flow.XboxClient", autospec=True)
        self.client = self.client_patch.start().return_value
        self.addCleanup(self.client_patch.stop)
        self.client.generate_auth_url.return_value = "https://login.live.com/authorize"
        self.client.exchange_code.return_value = {"access_token": "new-token"}
        self.client.get_consoles.return_value = CONSOLES[:1]
        self.addAsyncCleanup(self.flow._finish_oauth_setup)

    async def send(self, **values):
        return await self.flow.handle_driver_setup(UserDataResponse(values))

    async def start_new(self):
        await self.flow.handle_driver_setup(DriverSetupRequest(False, {}))
        await self.send(restore_from_backup="false")
        return await self.send(name="My Xbox", liveid="", client_id=CLIENT_ID, client_secret="")

    async def test_pending_then_single_console_saves_once(self):
        self.assertIsInstance(await self.start_new(), RequestUserInput)
        session = self.flow.oauth_session
        self.assertIsInstance(await self.send(oauth_action="continue"), RequestUserInput)
        self.client.exchange_code.assert_not_awaited()
        session.receive()
        self.assertIsInstance(await self.send(oauth_action="continue"), SetupComplete)
        saved = self.config.get("xbox_FD_001")
        self.assertEqual(saved.tokens, {"access_token": "new-token"})
        self.client.exchange_code.assert_awaited_once_with(
            "authorization-code", redirect_uri=session.redirect_uri
        )
        self.client.generate_auth_url.assert_called_once_with(
            redirect_uri=session.redirect_uri, state=session.state
        )
        self.client.close.assert_awaited_once()
        self.assertIsNone(self.flow.oauth_session)
        self.assertIsNone(session.result)

    async def test_multiple_consoles_prompt_then_save(self):
        self.client.get_consoles.return_value = CONSOLES
        await self.start_new()
        self.flow.oauth_session.receive()
        screen = await self.send(oauth_action="continue")
        self.assertIsInstance(screen, RequestUserInput)
        self.assertEqual(list(self.config.all()), [])
        self.assertIsInstance(await self.send(liveid="FD.002"), SetupComplete)
        self.assertEqual(self.config.get("xbox_FD_002").liveid, "FD.002")
        self.client.exchange_code.assert_awaited_once()

    async def test_restart_and_abort_release_session(self):
        await self.start_new()
        old = self.flow.oauth_session
        old.status = "expired"
        await self.send(oauth_action="restart")
        self.assertIsNot(self.flow.oauth_session, old)
        old.close.assert_awaited()
        active = self.flow.oauth_session
        await self.flow.handle_driver_setup(AbortDriverSetup(IntegrationSetupError.OTHER))
        active.close.assert_awaited()
        self.assertIsNone(self.flow.oauth_session)
        self.assertIsNone(self.flow.pending_device_config)
        self.assertEqual(list(self.config.all()), [])
        await self.start_new()
        self.assertIsNotNone(self.flow.oauth_session)

    async def test_exchange_failure_is_safe_and_restartable(self):
        self.client.exchange_code.side_effect = RuntimeError("secret token must not appear")
        await self.start_new()
        self.flow.oauth_session.receive()
        screen = await self.send(oauth_action="continue")
        self.assertIsInstance(screen, RequestUserInput)
        self.assertNotIn("secret token", str(screen))
        self.assertEqual(list(self.config.all()), [])
        self.client.close.assert_awaited_once()
        await self.send(oauth_action="restart")
        self.assertEqual(self.flow.oauth_session.status, "pending")

    async def test_invalid_client_id_does_not_start_oauth(self):
        await self.flow.handle_driver_setup(DriverSetupRequest(False, {}))
        await self.send(restore_from_backup="false")
        screen = await self.send(client_id="wrong")
        self.assertIsInstance(screen, RequestUserInput)
        self.assertIsNone(self.flow.oauth_session)

    async def start_update(self, action):
        self.config.add_or_update(XboxConfig(
            identifier="legacy-id", name="Saved Xbox", liveid="FD.001",
            client_id=CLIENT_ID, tokens={"access_token": "old-token"},
        ))
        await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))
        await self.send(action=action, choice="legacy-id")

    async def test_reauthorization_preserves_identifier_and_updates_tokens(self):
        await self.start_update("oauth")
        self.assertEqual(self.config.get("legacy-id").tokens["access_token"], "old-token")
        self.flow.oauth_session.receive()
        self.assertIsInstance(await self.send(oauth_action="continue"), SetupComplete)
        self.assertEqual(self.config.get("legacy-id").tokens["access_token"], "new-token")
        self.assertEqual(len(list(self.config.all())), 1)

    async def test_wrong_account_reauthorization_preserves_saved_tokens(self):
        self.client.get_consoles.return_value = CONSOLES[1:]
        await self.start_update("oauth")
        self.flow.oauth_session.receive()
        screen = await self.send(oauth_action="continue")
        self.assertIsInstance(screen, RequestUserInput)
        self.assertIn("The selected console was not found on this account.", str(screen))
        self.assertEqual(self.config.get("legacy-id").tokens["access_token"], "old-token")

    async def test_add_picker_assigns_identifier_before_framework_save(self):
        self.client.get_consoles.return_value = CONSOLES
        await self.start_update("add")
        await self.send(name="Another Xbox", liveid="", client_id=CLIENT_ID, client_secret="")
        self.flow.oauth_session.receive()
        self.assertIsInstance(await self.send(oauth_action="continue"), RequestUserInput)
        self.assertEqual(self.flow.pending_device_config.identifier, "")
        self.assertIsInstance(await self.send(liveid="FD.002"), SetupComplete)
        self.assertEqual(self.config.get("xbox_FD_002").liveid, "FD.002")
        self.assertEqual(self.config.get("legacy-id").tokens["access_token"], "old-token")
        self.client.exchange_code.assert_awaited_once()

    async def test_add_picker_does_not_overwrite_existing_console(self):
        self.client.get_consoles.return_value = CONSOLES
        await self.start_update("add")
        # Use a canonical identifier for the existing console in this scenario.
        self.config.add_or_update(XboxConfig(identifier="xbox_FD_001", liveid="FD.001"))
        await self.send(name="Another Xbox", liveid="", client_id=CLIENT_ID, client_secret="")
        self.flow.oauth_session.receive()
        await self.send(oauth_action="continue")
        self.assertIsInstance(await self.send(liveid="FD.001"), SetupError)
        self.assertEqual(self.config.get("xbox_FD_001").tokens, {})
        self.assertIsNone(self.flow.pending_device_config)
        self.assertIsNone(self.flow.oauth_session)

    async def test_update_picker_collision_preserves_both_saved_configs(self):
        self.client.get_consoles.return_value = CONSOLES[1:]
        await self.start_update("update")
        self.config.add_or_update(XboxConfig(
            identifier="xbox_FD_002", liveid="FD.002", tokens={"access_token": "other-token"},
        ))
        await self.send(name="Saved Xbox", liveid="FD.001", client_id=CLIENT_ID, client_secret="")
        self.flow.oauth_session.receive()
        self.assertIsInstance(await self.send(oauth_action="continue"), RequestUserInput)
        self.assertIsInstance(await self.send(liveid="FD.002"), SetupError)
        self.assertEqual(self.config.get("legacy-id").tokens["access_token"], "old-token")
        self.assertEqual(self.config.get("xbox_FD_002").tokens["access_token"], "other-token")

    async def test_no_consoles_displays_safe_provider_error(self):
        self.client.get_consoles.return_value = []
        await self.start_new()
        self.flow.oauth_session.receive()
        screen = await self.send(oauth_action="continue")
        self.assertIsInstance(screen, RequestUserInput)
        self.assertIn("No consoles could be found on this account.", str(screen))
        self.assertEqual(list(self.config.all()), [])
        await self.send(oauth_action="restart")
        self.assertEqual(self.flow.oauth_session.status, "pending")

    async def test_denied_sign_in_does_not_exchange(self):
        await self.start_new()
        self.flow.oauth_session.status = "denied"
        self.flow.oauth_session.result = OAuthCallbackResult("test-state", error="access_denied")
        self.assertIsInstance(await self.send(oauth_action="continue"), RequestUserInput)
        self.client.exchange_code.assert_not_awaited()
        self.assertEqual(list(self.config.all()), [])

    async def test_ordinary_update_also_authorizes(self):
        await self.start_update("update")
        await self.send(name="Renamed Xbox", liveid="FD.001", client_id=CLIENT_ID, client_secret="")
        self.assertIsNotNone(self.flow.oauth_session)
        self.flow.oauth_session.receive()
        self.assertIsInstance(await self.send(oauth_action="continue"), SetupComplete)
        self.assertEqual(self.config.get("legacy-id").name, "Renamed Xbox")


class AuthorizationURLTests(unittest.TestCase):
    def test_provider_url_contains_session_redirect_and_state(self):
        url = XboxClient(CLIENT_ID).generate_auth_url(
            redirect_uri="https://relay.example/oauth/callback", state="session-state"
        )
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["redirect_uri"], ["https://relay.example/oauth/callback"])
        self.assertEqual(params["state"], ["session-state"])
        self.assertEqual(params["client_id"], [CLIENT_ID])
