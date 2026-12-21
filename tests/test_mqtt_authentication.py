"""Tests for MQTT authentication through Emerald's custom authorizer.

The sign-in token is fixed into the MQTT client when it is built, so the SDK's
auto-reconnect replays it even after it expires. Most of these tests cover
getting a fresh token into a new client when that happens.
"""

import re
import threading
from unittest.mock import Mock

import pytest
from awscrt import mqtt5
from requests.exceptions import RequestException

from emerald_hws import EmeraldAuthError, EmeraldConnectionError, EmeraldHWS
from emerald_hws.emeraldhws import _SIGN_IN_COOLDOWN, _SIGN_IN_RETRY_DELAY
from .conftest import MOCK_PROPERTY_RESPONSE_SELF, mark_connected

REFUSED_CODES = [
    mqtt5.ConnectReasonCode.CLIENT_IDENTIFIER_NOT_VALID,
    mqtt5.ConnectReasonCode.BAD_USERNAME_OR_PASSWORD,
    mqtt5.ConnectReasonCode.NOT_AUTHORIZED,
]


def _issue_token(mock_requests, token):
    mock_requests.post.return_value.json.return_value = {"code": 200, "token": token}


@pytest.fixture
def client(mock_requests, mock_mqtt5_client_builder, mocker):
    """A client that has completed connect() using the token "first+/="."""
    _issue_token(mock_requests, "first+/=")
    mock_requests.get.return_value.json.return_value = MOCK_PROPERTY_RESPONSE_SELF
    hws = EmeraldHWS("test@example.com", "password")
    mark_connected(hws, mocker)
    hws.connect()
    hws._next_sign_in = 0.0  # as if connect() was long ago
    yield hws
    hws.disconnect()


def _builds(mock_builder):
    """Keyword arguments of each MQTT client built so far."""
    return [
        c.kwargs for c in mock_builder.websockets_with_custom_authorizer.call_args_list
    ]


def _refuse(client, reason_code):
    """Deliver a failed connection and wait for any re-login it starts."""
    client.on_lifecycle_connection_failure(
        Mock(connack_packet=Mock(reason_code=reason_code, reason_string=None))
    )
    for thread in threading.enumerate():
        if thread.name == "emeraldhws-auth-refresh":
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_connects_with_custom_authorizer(client, mock_mqtt5_client_builder):
    (build,) = _builds(mock_mqtt5_client_builder)

    assert build["auth_authorizer_name"] == "EmeraldCustomAuthorizer-PROD"
    assert build["auth_token_key_name"] == "token"
    assert build["auth_token_value"] == "first%2B%2F%3D"
    assert re.fullmatch(r"app_android_[0-9a-f]{8}", build["client_id"])


def test_reconnect_uses_fresh_token_and_client_id(
    client, mock_requests, mock_mqtt5_client_builder
):
    _issue_token(mock_requests, "second")

    client.reconnectMQTT()

    first, second = _builds(mock_mqtt5_client_builder)
    assert second["auth_token_value"] == "second"
    assert second["client_id"] != first["client_id"]


def test_failed_sign_in_leaves_existing_client_running(client, mock_requests):
    existing = client.mqttClient
    mock_requests.post.side_effect = RequestException("api down")

    with pytest.raises(EmeraldConnectionError):
        client.reconnectMQTT()

    assert client.mqttClient is existing
    existing.stop.assert_not_called()


@pytest.mark.parametrize("reason_code", REFUSED_CODES)
def test_refusal_rebuilds_with_fresh_token(
    client, mock_requests, mock_mqtt5_client_builder, mocker, reason_code
):
    mocker.patch.object(client._connection_event, "is_set", return_value=False)
    _issue_token(mock_requests, "second")

    _refuse(client, reason_code)

    builds = _builds(mock_mqtt5_client_builder)
    assert len(builds) == 2
    assert builds[1]["auth_token_value"] == "second"


def test_repeated_refusals_respect_cooldown(client, mock_requests, mocker):
    mocker.patch.object(client._connection_event, "is_set", return_value=False)
    mock_requests.post.reset_mock()

    _refuse(client, mqtt5.ConnectReasonCode.NOT_AUTHORIZED)
    _refuse(client, mqtt5.ConnectReasonCode.NOT_AUTHORIZED)
    assert mock_requests.post.call_count == 1

    client._next_sign_in -= _SIGN_IN_COOLDOWN
    _refuse(client, mqtt5.ConnectReasonCode.NOT_AUTHORIZED)
    assert mock_requests.post.call_count == 2


def test_failed_refresh_is_not_raised(client, mock_requests, mocker, caplog):
    mocker.patch.object(client._connection_event, "is_set", return_value=False)
    mock_requests.post.side_effect = RequestException("api down")

    client._refresh_refused_connection(client.mqttClient)

    assert "Failed to reconnect after the broker refused" in caplog.text


def test_refusal_after_disconnect_is_ignored(client, mock_requests):
    client.disconnect()
    mock_requests.post.reset_mock()

    _refuse(client, mqtt5.ConnectReasonCode.NOT_AUTHORIZED)

    mock_requests.post.assert_not_called()
    assert client.mqttClient is None


def test_other_failures_do_not_sign_in(client, mock_requests, mocker):
    mocker.patch.object(client._connection_event, "is_set", return_value=False)
    mock_requests.post.reset_mock()

    _refuse(client, mqtt5.ConnectReasonCode.SERVER_UNAVAILABLE)

    mock_requests.post.assert_not_called()


def test_disconnect_while_refresh_is_queued_is_not_undone(
    client, mock_requests, mock_mqtt5_client_builder
):
    """disconnect() can win the lock the refresh is waiting for."""
    refused = client.mqttClient
    client.disconnect()
    mock_requests.post.reset_mock()

    client._refresh_refused_connection(refused)

    mock_requests.post.assert_not_called()
    assert client.mqttClient is None
    assert len(_builds(mock_mqtt5_client_builder)) == 1


def test_down_connection_is_rebuilt_with_existing_token_if_sign_in_fails(
    client, mock_requests, mock_mqtt5_client_builder, mocker
):
    mocker.patch.object(client._connection_event, "is_set", return_value=False)
    mock_requests.post.return_value.json.return_value = {"code": 401}
    mock_requests.post.return_value.status_code = 401

    client.reconnectMQTT(skip_if_connected=True)

    builds = _builds(mock_mqtt5_client_builder)
    assert len(builds) == 2
    assert builds[1]["auth_token_value"] == builds[0]["auth_token_value"]


def test_control_command_never_raises_auth_error(client, mocker):
    mocker.patch.object(client._connection_event, "is_set", return_value=False)
    mocker.patch.object(client._connection_event, "wait", return_value=False)
    mocker.patch.object(client, "reconnectMQTT", side_effect=EmeraldAuthError("no"))

    with pytest.raises(EmeraldConnectionError):
        client.turnOn("hws-1111-aaaa-2222-bbbb")


def test_rebuilds_while_down_share_the_sign_in_cooldown(client, mock_requests, mocker):
    mocker.patch.object(client._connection_event, "is_set", return_value=False)
    mock_requests.post.reset_mock()

    for _ in range(3):
        client.reconnectMQTT(skip_if_connected=True)

    assert mock_requests.post.call_count == 1


def test_transient_sign_in_failure_retries_sooner(client, mock_requests, mocker):
    mocker.patch.object(client._connection_event, "is_set", return_value=False)
    mock_requests.post.side_effect = RequestException("dns")
    _refuse(client, mqtt5.ConnectReasonCode.NOT_AUTHORIZED)

    mock_requests.post.side_effect = None
    _issue_token(mock_requests, "second")
    client._next_sign_in -= _SIGN_IN_RETRY_DELAY
    _refuse(client, mqtt5.ConnectReasonCode.NOT_AUTHORIZED)

    assert client.token == "second"


def test_refused_connect_fails_fast_and_can_be_retried(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    _issue_token(mock_requests, "first")
    mock_requests.get.return_value.json.return_value = MOCK_PROPERTY_RESPONSE_SELF
    hws = EmeraldHWS("test@example.com", "password")
    wait = mocker.patch.object(hws._connection_event, "wait", return_value=False)
    mqtt_client = (
        mock_mqtt5_client_builder.websockets_with_custom_authorizer.return_value
    )
    mqtt_client.start.side_effect = lambda: _refuse(
        hws, mqtt5.ConnectReasonCode.NOT_AUTHORIZED
    )

    with pytest.raises(EmeraldConnectionError, match="refused"):
        hws.connect()

    assert wait.call_count == 1
    assert mock_requests.post.call_count == 1
    mqtt_client.subscribe.assert_not_called()
    mqtt_client.stop.assert_called_once()
    assert hws.mqttClient is None

    mqtt_client.start.side_effect = None
    _issue_token(mock_requests, "second")
    mark_connected(hws, mocker)
    hws.connect()

    assert _builds(mock_mqtt5_client_builder)[-1]["auth_token_value"] == "second"
    hws.disconnect()
