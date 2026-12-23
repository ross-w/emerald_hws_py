"""Tests for reconnection behaviour and state persistence."""

import json
import logging
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from awscrt import mqtt5

from emerald_hws import EmeraldHWS, EmeraldTimeoutError
from .conftest import (
    MOCK_LOGIN_RESPONSE,
    MOCK_PROPERTY_RESPONSE_MIXED,
    MOCK_PROPERTY_RESPONSE_SELF,
    mark_connected,
)


def _mock_api(mock_requests, property_response=MOCK_PROPERTY_RESPONSE_SELF):
    """Point the mocked REST layer at a login and a property list."""
    mock_login = Mock()
    mock_login.json.return_value = MOCK_LOGIN_RESPONSE
    mock_requests.post.return_value = mock_login

    mock_properties = Mock()
    mock_properties.json.return_value = property_response
    mock_requests.get.return_value = mock_properties


def test_auto_connection_on_operation_when_disconnected(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that operations auto-connect when client is disconnected."""
    mock_login = Mock()
    mock_login.json.return_value = MOCK_LOGIN_RESPONSE
    mock_requests.post.return_value = mock_login

    mock_properties = Mock()
    mock_properties.json.return_value = MOCK_PROPERTY_RESPONSE_SELF
    mock_requests.get.return_value = mock_properties

    # Create client but don't connect
    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)

    assert not client._setup_complete

    # Attempt operation - should auto-connect
    hws_id = "hws-1111-aaaa-2222-bbbb"
    client.turnOn(hws_id)

    # Verify auto-connection occurred
    assert client._setup_complete
    assert mock_mqtt5_client_builder.websockets_with_custom_authorizer.called


def test_status_requested_via_mqtt_on_initial_connect(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that connect() sends a comp_query to every HWS it discovers.

    getAllHWS() seeds last_state from the REST API, which now lags behind what
    the device reports over MQTT. connect() therefore does what reconnectMQTT
    already did and asks each device for its live status, so a fresh session is
    not left showing stale values until the next unsolicited upload_status.
    """
    _mock_api(mock_requests, MOCK_PROPERTY_RESPONSE_MIXED)

    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)
    client.connect()

    mqtt_client = (
        mock_mqtt5_client_builder.websockets_with_custom_authorizer.return_value
    )

    # One comp_query per heat pump - the self-owned one and the shared one.
    expected = {
        "hws-1111-aaaa-2222-bbbb": ("prop-aaaa-1111-bbbb-2222", "aabbccddeeff"),
        "hws-9999-eeee-8888-ffff": ("prop-9999-eeee-8888-ffff", "112233445566"),
    }
    assert mqtt_client.publish.call_count == len(expected)

    seen = {}
    for call in mqtt_client.publish.call_args_list:
        packet = call[0][0]
        header, body = json.loads(packet.payload)
        assert header["command"] == "comp_query"
        assert header["direction"] == "app2gw"
        assert header["namespace"] == "business"
        assert body == {}
        assert packet.topic == "ep/heat_pump/to_gw/{}".format(header["device_id"])
        seen[header["device_id"]] = (header["property_id"], header["hw_id"])

    assert seen == expected


def test_status_not_requested_again_on_redundant_connect(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that a second connect() on a live client sends no further comp_query.

    connect() is called lazily from getFullStatus/listHWS on every cold read, so
    the refresh must sit behind the _setup_complete early return - otherwise
    routine reads would fan out a comp_query burst each time.
    """
    _mock_api(mock_requests)

    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)
    client.connect()

    mqtt_client = (
        mock_mqtt5_client_builder.websockets_with_custom_authorizer.return_value
    )
    assert mqtt_client.publish.call_count == 1
    mqtt_client.publish.reset_mock()

    client.connect()

    mqtt_client.publish.assert_not_called()


def test_status_request_failure_on_initial_connect_is_non_fatal(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that connect() still completes when the startup comp_query fails.

    A device that is offline at startup must not stop the client being usable -
    the refresh is best-effort, swallowed by _request_status_updates_safe.
    """
    _mock_api(mock_requests)

    mqtt_client = (
        mock_mqtt5_client_builder.websockets_with_custom_authorizer.return_value
    )
    mqtt_client.publish.return_value.result.side_effect = Exception(
        "MQTT publish failed"
    )

    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)

    client.connect()

    # The refresh was attempted and failed, not skipped - without this the test
    # would pass vacuously if connect() stopped refreshing altogether.
    assert mqtt_client.publish.call_count == 1
    header, _ = json.loads(mqtt_client.publish.call_args[0][0].payload)
    assert header["command"] == "comp_query"

    assert client._setup_complete is True
    assert client.mqttClient is not None
    # Subscriptions and timers were still set up before the failed refresh.
    mqtt_client.subscribe.assert_called_once()
    assert client.reconnect_timer is not None
    assert client.health_check_timer is not None
    client.reconnect_timer.cancel()
    client.health_check_timer.cancel()


def test_concurrent_status_refresh_collapses_into_one(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that a refresh starting while another is in flight is skipped.

    connect() releases _connect_lock before refreshing, so a scheduled
    reconnect or a resume callback can start its own refresh over the top.
    They cover the same devices, so the second must be dropped rather than
    doubling the comp_query burst.
    """
    _mock_api(mock_requests)

    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)
    client.connect()

    started = threading.Event()
    release = threading.Event()

    def blocked_refresh():
        started.set()
        assert release.wait(timeout=5)

    request_all = mocker.patch.object(
        client, "requestAllStatusUpdates", side_effect=blocked_refresh
    )

    first = threading.Thread(target=client._request_status_updates_safe)
    first.start()
    try:
        assert started.wait(timeout=5), "first refresh never started"

        # Second refresh arrives while the first still holds the lock.
        client._request_status_updates_safe()
        assert request_all.call_count == 1
    finally:
        release.set()
        first.join(timeout=5)

    assert request_all.call_count == 1

    # The lock is released afterwards, so a later refresh still runs.
    client._request_status_updates_safe()
    assert request_all.call_count == 2


def test_nested_status_refresh_does_not_recurse(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that a refresh reaching back into itself on one thread is a no-op.

    The guard lock is non-reentrant precisely so that such a path stops here
    instead of spawning a nested thread pool each time.
    """
    _mock_api(mock_requests)

    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)
    client.connect()

    depth = []

    def reenter():
        depth.append(len(depth) + 1)
        client._request_status_updates_safe()

    mocker.patch.object(client, "requestAllStatusUpdates", side_effect=reenter)

    client._request_status_updates_safe()

    assert depth == [1], f"refresh recursed {len(depth)} levels deep"


def test_status_refresh_skipped_when_setup_torn_down(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that a refresh is skipped if disconnect() lands underneath it.

    connect() refreshes outside _connect_lock, so disconnect() can null the
    client in between. Asking over a dead client is pointless.
    """
    _mock_api(mock_requests)

    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)
    client.connect()

    request_all = mocker.patch.object(client, "requestAllStatusUpdates")

    client.disconnect()
    client._request_status_updates_safe()

    request_all.assert_not_called()
    # The early return must not leak the guard, or this one skip would disable
    # every later refresh for the life of the process.
    assert not client._status_refresh_lock.locked()


def test_status_refresh_failure_releases_the_guard(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that a raising refresh does not wedge the guard lock shut.

    Without the finally, one failed refresh would silently disable every later
    one for the life of the process.
    """
    _mock_api(mock_requests)

    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)
    client.connect()

    request_all = mocker.patch.object(
        client,
        "requestAllStatusUpdates",
        side_effect=[Exception("Connection lost"), None],
    )

    client._request_status_updates_safe()
    client._request_status_updates_safe()

    assert request_all.call_count == 2


def test_status_requested_via_mqtt_during_reconnection(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that comp_query is sent via MQTT during reconnection to refresh state.

    When reconnecting, requestAllStatusUpdates() sends comp_query MQTT messages
    to each HWS to trigger them to report their current status. This is what
    the official Emerald app does and avoids replacing MQTT state with stale API data.
    """
    mock_login = Mock()
    mock_login.json.return_value = MOCK_LOGIN_RESPONSE
    mock_requests.post.return_value = mock_login

    mock_properties = Mock()
    mock_properties.json.return_value = MOCK_PROPERTY_RESPONSE_SELF
    mock_requests.get.return_value = mock_properties

    # Execute
    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)
    client.connect()

    mqtt_client = (
        mock_mqtt5_client_builder.websockets_with_custom_authorizer.return_value
    )

    # Record publish call count after initial connect
    publish_count_after_connect = mqtt_client.publish.call_count

    # Reconnect — should send comp_query via MQTT publish
    client.reconnectMQTT()

    # Verify MQTT publish was called during reconnect (for comp_query)
    assert mqtt_client.publish.call_count > publish_count_after_connect

    # Verify the payload is a comp_query with correct device details
    publish_calls_after = mqtt_client.publish.call_args_list[
        publish_count_after_connect:
    ]
    assert len(publish_calls_after) >= 1

    packet = publish_calls_after[0][0][0]  # first new call, positional arg
    assert packet.topic == "ep/heat_pump/to_gw/hws-1111-aaaa-2222-bbbb"
    payload = json.loads(packet.payload)
    assert payload[0]["command"] == "comp_query"
    assert payload[0]["device_id"] == "hws-1111-aaaa-2222-bbbb"
    assert payload[0]["property_id"] == "prop-aaaa-1111-bbbb-2222"
    assert payload[0]["hw_id"] == "aabbccddeeff"
    assert payload[0]["direction"] == "app2gw"
    assert payload[1] == {}


def test_status_request_failure_during_reconnection_is_non_fatal(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that a failed MQTT status request during reconnect doesn't break the connection."""
    mock_login = Mock()
    mock_login.json.return_value = MOCK_LOGIN_RESPONSE
    mock_requests.post.return_value = mock_login

    mock_properties = Mock()
    mock_properties.json.return_value = MOCK_PROPERTY_RESPONSE_SELF
    mock_requests.get.return_value = mock_properties

    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)
    client.connect()

    # Make MQTT publish fail on reconnect (simulating MQTT issues)
    mqtt_client = (
        mock_mqtt5_client_builder.websockets_with_custom_authorizer.return_value
    )
    mqtt_client.publish.return_value.result.side_effect = Exception(
        "MQTT publish failed"
    )

    # Reconnect should not raise even if status request fails
    client.reconnectMQTT()

    # MQTT client should still be set up and connection healthy
    assert client.mqttClient is not None
    assert client._setup_complete is True


def test_status_request_exception_during_reconnection_is_non_fatal(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that reconnect survives when requestAllStatusUpdates raises an exception."""
    mock_login = Mock()
    mock_login.json.return_value = MOCK_LOGIN_RESPONSE
    mock_requests.post.return_value = mock_login

    mock_properties = Mock()
    mock_properties.json.return_value = MOCK_PROPERTY_RESPONSE_SELF
    mock_requests.get.return_value = mock_properties

    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)
    client.connect()

    # Make MQTT client None to simulate connection issue during status request
    mocker.patch.object(
        client, "requestAllStatusUpdates", side_effect=Exception("Connection lost")
    )

    # Reconnect should not raise
    client.reconnectMQTT()

    # MQTT client should still be set up and connection healthy
    assert client.mqttClient is not None
    assert client._setup_complete is True


def test_mqtt_subscriptions_after_reconnection(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that MQTT subscriptions are re-established after reconnection."""
    mock_login = Mock()
    mock_login.json.return_value = MOCK_LOGIN_RESPONSE
    mock_requests.post.return_value = mock_login

    mock_properties = Mock()
    mock_properties.json.return_value = MOCK_PROPERTY_RESPONSE_SELF
    mock_requests.get.return_value = mock_properties

    # Execute
    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)
    client.connect()

    # Track subscription calls
    subscribe_calls = []
    original_subscribe = mock_mqtt5_client_builder.websockets_with_custom_authorizer.return_value.subscribe

    def track_subscribe(*args, **kwargs):
        subscribe_calls.append(True)
        return original_subscribe(*args, **kwargs)

    mock_mqtt5_client_builder.websockets_with_custom_authorizer.return_value.subscribe = track_subscribe

    # Initial connection should subscribe
    initial_subscribe_count = len(subscribe_calls)

    # Reconnect - should subscribe again
    client.reconnectMQTT()

    # Verify subscription was called again
    assert len(subscribe_calls) > initial_subscribe_count


def test_disconnect_stops_mqtt_and_cancels_timers(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that disconnect() stops the MQTT client and cancels all timers."""
    mock_login = Mock()
    mock_login.json.return_value = MOCK_LOGIN_RESPONSE
    mock_requests.post.return_value = mock_login

    mock_properties = Mock()
    mock_properties.json.return_value = MOCK_PROPERTY_RESPONSE_SELF
    mock_requests.get.return_value = mock_properties

    client = EmeraldHWS("test@example.com", "password")
    mark_connected(client, mocker)
    client.connect()

    # Verify timers and client are active after connect
    assert client.mqttClient is not None
    assert client._setup_complete is True
    assert client.reconnect_timer is not None
    assert client.health_check_timer is not None

    # Capture MQTT client reference before disconnect clears it
    mqtt_client = client.mqttClient

    # Disconnect
    client.disconnect()

    # Verify stop() was called on the underlying MQTT client
    mqtt_client.stop.assert_called_once()

    # Verify everything is cleaned up
    assert client.mqttClient is None
    assert client._setup_complete is False
    assert client.reconnect_timer is None
    assert client.health_check_timer is None


def test_disconnect_handles_missing_client_gracefully(
    mock_requests, mock_mqtt5_client_builder, mocker
):
    """Test that disconnect() works even if MQTT client is already None."""
    client = EmeraldHWS("test@example.com", "password")

    # Should not raise even when nothing is connected
    client.disconnect()

    assert client.mqttClient is None
    assert client._setup_complete is False


HWS_IDS = ["hws-1111-aaaa-2222-bbbb", "hws-9999-eeee-8888-ffff"]


@pytest.fixture
def live(mock_requests, mock_mqtt5_client_builder):
    """A connected client with two heat pumps, plus the SDK side of it.

    `events` holds the callbacks given to the builder, to be fired as the SDK
    would. The mocked SDK client connects as soon as it is started.
    """
    _mock_api(mock_requests, MOCK_PROPERTY_RESPONSE_MIXED)
    builder = mock_mqtt5_client_builder.websockets_with_custom_authorizer
    sdk = builder.return_value
    sdk.start.side_effect = lambda: builder.call_args.kwargs[
        "on_lifecycle_connection_success"
    ](Mock())

    client = EmeraldHWS("test@example.com", "password")
    client.connect()
    yield SimpleNamespace(
        client=client, sdk=sdk, builder=builder, events=builder.call_args.kwargs
    )
    client.disconnect()


def _drop_and_reconnect(live):
    """Lose the connection and have the SDK bring it back by itself."""
    live.events["on_lifecycle_disconnection"](Mock())
    assert not live.client._connection_event.is_set()
    live.events["on_lifecycle_connection_success"](Mock())


def _join_restore():
    # In this order, as the first can start the second
    for name in (
        "emeraldhws-restore-after-reconnect",
        "emeraldhws-refresh-after-rebuild",
    ):
        for thread in threading.enumerate():
            if thread.name == name:
                thread.join(timeout=5)
                assert not thread.is_alive()


def _subscribed_ids(sdk):
    return [
        c.kwargs["subscribe_packet"].subscriptions[0].topic_filter.split("/")[-1]
        for c in sdk.subscribe.call_args_list
    ]


def _queried_ids(sdk):
    headers = [json.loads(c.args[0].payload)[0] for c in sdk.publish.call_args_list]
    assert all(h["command"] == "comp_query" for h in headers)
    return sorted(h["device_id"] for h in headers)


def test_first_connection_subscribes_once(live):
    """connect() subscribes, so the first connection must not do so as well."""
    _join_restore()
    assert _subscribed_ids(live.sdk) == HWS_IDS
    assert _queried_ids(live.sdk) == HWS_IDS


def test_sdk_reconnect_restores_subscriptions_then_status(live, mock_requests):
    """The broker forgets subscriptions on a drop, which froze the state."""
    live.sdk.reset_mock()
    mock_requests.post.reset_mock()

    _drop_and_reconnect(live)
    _join_restore()

    assert _subscribed_ids(live.sdk) == HWS_IDS
    assert _queried_ids(live.sdk) == HWS_IDS
    # Asking before subscribing would lose the answer
    calls = [c[0] for c in live.sdk.method_calls]
    assert calls == ["subscribe", "subscribe", "publish", "publish"]
    # Same client throughout: no rebuild, no sign-in
    assert live.builder.call_count == 1
    mock_requests.post.assert_not_called()


def test_every_sdk_reconnect_restores_subscriptions(live):
    for _ in range(3):
        live.sdk.reset_mock()
        _drop_and_reconnect(live)
        _join_restore()
        assert _subscribed_ids(live.sdk) == HWS_IDS


def test_rebuilt_client_subscribes_once_then_restores_on_reconnect(live):
    """A rebuild is a first connection again, not an SDK reconnect."""
    live.sdk.reset_mock()
    live.client.reconnectMQTT()
    _join_restore()
    assert _subscribed_ids(live.sdk) == HWS_IDS

    live.sdk.reset_mock()
    live.events = live.builder.call_args.kwargs
    _drop_and_reconnect(live)
    _join_restore()
    assert _subscribed_ids(live.sdk) == HWS_IDS


@pytest.mark.parametrize("replaced", [False, True])
def test_restore_does_nothing_once_its_client_is_gone(live, replaced):
    """disconnect() or a rebuild can land before the restore thread runs."""
    client = live.client
    old = client.mqttClient
    client.disconnect()
    if replaced:
        client.mqttClient = Mock()
    live.sdk.reset_mock()
    live.builder.reset_mock()

    client._restore_after_reconnect(old)

    live.builder.assert_not_called()
    live.sdk.subscribe.assert_not_called()
    live.sdk.publish.assert_not_called()
    if replaced:
        client.mqttClient.subscribe.assert_not_called()
    else:
        assert client.mqttClient is None


def test_failed_resubscribe_rebuilds_the_client(live, mock_requests, caplog):
    """Otherwise the state stays frozen, although commands still work."""
    live.sdk.reset_mock()
    mock_requests.post.reset_mock()
    granted = mqtt5.SubackPacket(reason_codes=[mqtt5.SubackReasonCode.GRANTED_QOS_1])
    live.sdk.subscribe.return_value.result.side_effect = [
        TimeoutError("no SUBACK"),
        granted,
        granted,
    ]

    with caplog.at_level(logging.WARNING, logger="emerald_hws"):
        _drop_and_reconnect(live)
        _join_restore()

    assert "Failed to resubscribe after reconnecting" in caplog.text
    assert live.builder.call_count == 2
    live.sdk.stop.assert_called_once()
    assert _subscribed_ids(live.sdk) == HWS_IDS * 2
    assert _queried_ids(live.sdk) == HWS_IDS
    # The token was issued moments ago, so a flapping link must not cost sign-ins
    mock_requests.post.assert_not_called()


def test_resubscribe_that_keeps_failing_rebuilds_only_once(live, caplog):
    live.sdk.subscribe.return_value.result.side_effect = Exception("no SUBACK")

    with caplog.at_level(logging.WARNING, logger="emerald_hws"):
        _drop_and_reconnect(live)
        _join_restore()

    assert "Failed to rebuild the connection" in caplog.text
    assert live.builder.call_count == 2


@pytest.mark.parametrize("back_up", [False, True])
def test_no_rebuild_if_the_connection_dropped_again(live, back_up):
    """The next connection has its own restore, so leave the SDK to it."""
    failed = threading.Event()

    def result(timeout):
        if failed.is_set():
            return mqtt5.SubackPacket(
                reason_codes=[mqtt5.SubackReasonCode.GRANTED_QOS_1]
            )
        failed.set()
        live.events["on_lifecycle_disconnection"](Mock())
        if back_up:
            live.events["on_lifecycle_connection_success"](Mock())
        raise Exception("dropped again")

    live.sdk.subscribe.return_value.result.side_effect = result
    _drop_and_reconnect(live)
    _join_restore()

    assert live.builder.call_count == 1
    live.sdk.stop.assert_not_called()


def test_refresh_in_flight_is_repeated_after_resubscribing(live, mocker):
    """It may have asked before we were subscribed, losing the answers."""
    started = threading.Event()
    release = threading.Event()

    def refresh():
        started.set()
        assert release.wait(timeout=5)

    request_all = mocker.patch.object(
        live.client, "requestAllStatusUpdates", side_effect=refresh
    )
    first = threading.Thread(target=live.client._request_status_updates_safe)
    first.start()
    try:
        assert started.wait(timeout=5)
        # However often this happens, asking once more is enough
        for _ in range(3):
            _drop_and_reconnect(live)
            _join_restore()
        assert request_all.call_count == 1
    finally:
        release.set()
        first.join(timeout=5)

    assert request_all.call_count == 2


def _rebuild_during_outage(live, mocker, on_wait=lambda: None):
    """Have reconnectMQTT give up on a new client that has not connected."""
    live.sdk.reset_mock()
    live.sdk.start.side_effect = None
    waiting = live.sdk.subscribe.return_value.result

    def result(timeout):
        on_wait()
        raise TimeoutError

    waiting.side_effect = result
    wait = mocker.patch.object(
        live.client._connection_event, "wait", return_value=False
    )
    with pytest.raises(EmeraldTimeoutError):
        live.client.reconnectMQTT(reason="health_check")
    mocker.stop(wait)
    waiting.side_effect = None
    waiting.return_value = None


def test_status_requested_when_a_rebuilt_client_connects_late(live, mocker):
    """The rebuild gave up during an outage, so nobody else asks afterwards."""
    _rebuild_during_outage(live, mocker)
    live.sdk.publish.assert_not_called()

    live.builder.call_args.kwargs["on_lifecycle_connection_success"](Mock())
    _join_restore()

    assert _queried_ids(live.sdk) == HWS_IDS
    assert live.builder.call_count == 2


def test_status_requested_when_connected_as_the_rebuild_gives_up(live, mocker):
    def connect():
        live.builder.call_args.kwargs["on_lifecycle_connection_success"](Mock())

    _rebuild_during_outage(live, mocker, on_wait=connect)
    _join_restore()

    assert _queried_ids(live.sdk) == HWS_IDS
    assert live.builder.call_count == 2


def test_refresh_overtaken_by_disconnect_does_not_reconnect(live):
    live.client.disconnect()
    live.builder.reset_mock()

    live.client.requestAllStatusUpdates()

    live.builder.assert_not_called()
    assert live.client.mqttClient is None


def test_pending_resubscribe_blocks_neither_callback_nor_commands(live):
    """Neither the SDK's thread nor a command may wait on the broker's reply."""
    waiting = threading.Event()
    release = threading.Event()

    def result(timeout):
        waiting.set()
        assert release.wait(timeout=5)

    live.sdk.subscribe.return_value.result.side_effect = result
    try:
        _drop_and_reconnect(live)  # returns although no reply has arrived
        assert waiting.wait(timeout=5)

        command = threading.Thread(target=live.client.turnOn, args=(HWS_IDS[0],))
        command.start()
        command.join(timeout=2)
        assert not command.is_alive()
    finally:
        release.set()
        _join_restore()


def test_refused_subscription_is_logged(live, caplog):
    live.sdk.subscribe.return_value.result.return_value = mqtt5.SubackPacket(
        reason_codes=[mqtt5.SubackReasonCode.NOT_AUTHORIZED]
    )
    with caplog.at_level(logging.WARNING, logger="emerald_hws"):
        live.client.subscribeForUpdates(HWS_IDS[0])
    assert "refused the subscription" in caplog.text
    assert "NOT_AUTHORIZED" in caplog.text


def test_granted_subscription_is_not_reported_as_refused(live, caplog):
    live.sdk.subscribe.return_value.result.return_value = mqtt5.SubackPacket(
        reason_codes=[mqtt5.SubackReasonCode.GRANTED_QOS_1]
    )
    with caplog.at_level(logging.WARNING, logger="emerald_hws"):
        live.client.subscribeForUpdates(HWS_IDS[0])
    assert "refused" not in caplog.text


def test_disconnect_log_says_why(live, caplog):
    """A dropped socket has no DISCONNECT packet, only an exception."""
    with caplog.at_level(logging.INFO, logger="emerald_hws"):
        live.events["on_lifecycle_disconnection"](
            mqtt5.LifecycleDisconnectData(exception=Exception("PING_TIMEOUT"))
        )
    assert "PING_TIMEOUT" in caplog.text
