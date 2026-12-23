import json
import logging
import random
import threading
import time
import uuid
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
from datetime import datetime
from urllib.parse import quote

import requests
from awscrt import mqtt5
from awsiot import mqtt5_client_builder

# Bound by name so that patching the `requests` module (as the tests do) cannot
# turn these into Mocks, which are uncatchable.
from requests.exceptions import RequestException
from requests.exceptions import Timeout as RequestsTimeout

from .exceptions import (
    EmeraldApiError,
    EmeraldAuthError,
    EmeraldConnectionError,
    EmeraldError,
    EmeraldTimeoutError,
)

# Seconds. Generous, and just under the 30s the HA integration allows sign-in,
# so our typed error wins that race rather than the caller's own timeout.
DEFAULT_REQUEST_TIMEOUT = 25.0

# Credential rejection. The response status is the stronger signal; the body's
# "code" mirrors HTTP semantics but is weaker, so EmeraldAuthError records which
# one fired. Every other non-200 code stays retryable - Emerald has returned auth
# failures during its own outages.
_AUTH_STATUSES = frozenset({401, 403})
_AUTH_BODY_CODES = frozenset({401, 403})

# CONNACK codes that mean the broker refused who we are, so retrying with the same
# token cannot succeed.
_MQTT_REFUSED_CODES = frozenset(
    {
        mqtt5.ConnectReasonCode.CLIENT_IDENTIFIER_NOT_VALID,
        mqtt5.ConnectReasonCode.BAD_USERNAME_OR_PASSWORD,
        mqtt5.ConnectReasonCode.NOT_AUTHORIZED,
    }
)

# Seconds to wait after a sign-in before another may be made just to recover a
# connection that is down. A broker that keeps refusing us must not turn every
# retry into a sign-in. Shorter when the sign-in itself failed in a way that may
# clear quickly.
_SIGN_IN_COOLDOWN = 300.0
_SIGN_IN_RETRY_DELAY = 30.0


@contextmanager
def _try_acquire(lock):
    """Acquire lock without blocking, yielding whether it was taken.

    Releases on the way out only if this block is what acquired it, so an
    early return or a raise inside the body cannot leak the lock, and a body
    that never got it cannot release someone else's hold. That last part is
    why this tracks a flag rather than checking lock.locked() on exit -
    locked() cannot distinguish our hold from another thread's.
    """
    acquired = lock.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


class EmeraldHWS:
    """Implementation of the web API for Emerald Heat Pump Hot Water Systems"""

    COMMON_HEADERS = {
        "accept": "*/*",
        "content-type": "application/json",
        "user-agent": "EmeraldPlanet/2.5.3 (com.emerald-ems.customer; build:5; iOS 17.2.1) Alamofire/5.4.1",
        "accept-language": "en-GB;q=1.0, en-AU;q=0.9",
    }

    MQTT_HOST = "a13v32g67itvz9-ats.iot.ap-southeast-2.amazonaws.com"
    MQTT_AUTHORIZER_NAME = "EmeraldCustomAuthorizer-PROD"

    def __init__(
        self,
        email,
        password,
        update_callback=None,
        connection_timeout_minutes=720,
        health_check_minutes=60,
        request_timeout_seconds=DEFAULT_REQUEST_TIMEOUT,
        auth_error_callback=None,
    ):
        """Initialise the API client
        :param email: The email address for logging into the Emerald app
        :param password: The password for the supplied user account
        :param update_callback: Optional callback function to be called when an update is available
        :param connection_timeout_minutes: Optional timeout in minutes before reconnecting MQTT (default: 720 minutes/12 hours)
        :param health_check_minutes: Optional interval in minutes to check for message activity (default: 60 minutes/1 hour)
        :param request_timeout_seconds: Optional per-request timeout in seconds for
            HTTP calls to the Emerald API (default: 25 seconds). Seconds, not minutes.
        :param auth_error_callback: Optional callback, given the EmeraldAuthError,
            for when Emerald rejects the credentials with an HTTP 401/403 while a
            connection is being rebuilt. Rebuilds mostly happen in the background,
            where there is no caller to raise to. Called on its own thread, and
            again on each later rejection.
        """

        self.email = email
        self.password = password
        self.token = ""
        self.properties = {}
        self.logger = logging.getLogger(__name__)
        self.update_callback = update_callback
        self.auth_error_callback = auth_error_callback
        self._state_lock = threading.RLock()  # Thread-safe lock for state operations
        self._connection_event = (
            threading.Event()
        )  # Event to signal when MQTT connection is established
        self._connect_lock = (
            threading.Lock()
        )  # Lock to prevent concurrent connect() calls
        self._mqtt_lock = (
            threading.RLock()
        )  # Lock to protect MQTT client lifecycle operations
        # Held for the duration of a status refresh. Non-reentrant and only
        # ever acquired non-blocking, so overlapping refreshes collapse into
        # one - see _request_status_updates_safe.
        self._status_refresh_lock = threading.Lock()
        # Set to have whoever holds that lock go round again before finishing
        self._status_refresh_again = threading.Event()
        # Same non-blocking use, for the re-login after a refused connection -
        # see _refresh_refused_connection.
        self._auth_refresh_lock = threading.Lock()
        # time.monotonic() before which recovery should not sign in again
        self._next_sign_in = 0.0
        # (email, password) last used to sign in
        self._signed_in_as = None
        # CONNACK code if the broker refused the current token, else None
        self._refused_code = None
        # Identifies the current MQTT client to its callbacks, so that late events
        # from one we have stopped are ignored. The lock makes that check atomic
        # with acting on the event; never take _mqtt_lock while holding it, as
        # connectMQTT holds that one while waiting for these very callbacks.
        self._mqtt_session = None
        self._session_lock = threading.RLock()
        # Whether the current MQTT client's next connection must restore our
        # subscriptions, because nobody is waiting to subscribe on it
        self._restore_on_connect = False
        # Counts connections, to tell whether one was lost and replaced meanwhile
        self._connection_count = 0
        # Tracks whether connect() has finished its full setup (login, HWS
        # discovery, MQTT, subscriptions, timers). This is NOT a measure of
        # whether the socket is currently up - transient disconnects leave it
        # True on purpose, so that getFullStatus/listHWS do not call connect()
        # and stand up a competing MQTT connection. For live connection state,
        # use self._connection_event.
        self._setup_complete = False
        self.mqttClient = None  # Initialise to None

        # Convert minutes to seconds for internal use
        self.connection_timeout = connection_timeout_minutes * 60.0
        self.health_check_interval = (
            health_check_minutes * 60.0 if health_check_minutes > 0 else 0
        )
        self.request_timeout = request_timeout_seconds
        self.last_message_time = None
        self.health_check_timer = None
        self.reconnect_timer = None

        # Connection state tracking
        self.connection_state = "initial"  # possible states: initial, connected, failed
        self.consecutive_failures = 0
        self.max_backoff_seconds = 60  # Maximum backoff of 1 minute

        # Ensure reasonable minimum values (e.g., at least 5 minutes for connection timeout)
        if connection_timeout_minutes < 5 and connection_timeout_minutes != 0:
            self.logger.warning(
                "emeraldhws: Connection timeout too short, setting to minimum of 5 minutes"
            )
            self.connection_timeout = 5 * 60.0

        # Ensure reasonable minimum values for health check (e.g., at least 5 minutes)
        if 0 < health_check_minutes < 5:
            self.logger.warning(
                "emeraldhws: Health check interval too short, setting to minimum of 5 minutes"
            )
            self.health_check_interval = 5 * 60.0

    def _api_request(
        self, method, url, headers, error_message, payload=None, allow_auth_error=False
    ):
        """Call the Emerald API and return its parsed body plus HTTP status.

        All HTTP error classification lives here so both endpoints agree on what
        counts as a credential rejection and what counts as retryable.

        :param allow_auth_error: whether this endpoint may raise EmeraldAuthError.
            Only sign-in passes True - a refused token elsewhere is not proof the
            password is wrong.
        :returns: (body, status_code), where body is a dict whose "code" is 200
        :raises EmeraldTimeoutError: the request did not complete in time
        :raises EmeraldConnectionError: no response arrived
        :raises EmeraldAuthError: sign-in was rejected on the credentials
        :raises EmeraldApiError: any other unusable response
        """
        request = requests.post if method == "post" else requests.get
        kwargs = {"headers": headers, "timeout": self.request_timeout}
        if payload is not None:
            kwargs["json"] = payload

        # Every wrap below chains the original: callers walk __cause__ to
        # recognise the underlying transport failure.
        try:
            response = request(url, **kwargs)
        except RequestsTimeout as e:
            raise EmeraldTimeoutError(
                f"Timed out calling {url} after {self.request_timeout}s"
            ) from e
        except RequestException as e:
            raise EmeraldConnectionError(f"Unable to reach {url}: {e}") from e

        status = getattr(response, "status_code", None)

        try:
            body = response.json()
        except ValueError as e:
            # An HTML error page or captive portal - raised in the handler so
            # __cause__ keeps the decode error.
            self.logger.warning(
                f"emeraldhws: Unparseable body from {url} (HTTP {status})"
            )
            raise EmeraldApiError(error_message, status_code=status) from e

        if not isinstance(body, dict):
            self.logger.warning(
                f"emeraldhws: Non-object body from {url} (HTTP {status})"
            )
            raise EmeraldApiError(error_message, status_code=status)

        code = body.get("code")
        if code == 200:
            # The body is authoritative for success, so a good payload behind an
            # odd status still works.
            return body, status

        api_message = body.get("message")
        self.logger.warning(
            f"emeraldhws: {url} refused: HTTP {status}, api code {code}, "
            f"message {api_message!r}"
        )

        if allow_auth_error:
            evidence = None
            if status in _AUTH_STATUSES:
                evidence = "http_status"
            elif code in _AUTH_BODY_CODES and 200 <= status < 300:
                # Only from an otherwise-ok response: a 5xx carrying this code
                # is an outage, not a verdict on the password.
                evidence = "body_code"
            if evidence:
                raise EmeraldAuthError(
                    error_message,
                    status_code=status,
                    api_code=code,
                    api_message=api_message,
                    auth_evidence=evidence,
                )

        raise EmeraldApiError(
            error_message, status_code=status, api_code=code, api_message=api_message
        )

    def getLoginToken(self):
        """Performs an API request to get a token from the API

        :returns: True on success
        :raises EmeraldAuthError: the credentials were rejected at sign-in
        :raises EmeraldApiError: the API answered with something unusable
        :raises EmeraldConnectionError: the API could not be reached
        :raises EmeraldTimeoutError: the request did not complete in time
        """
        url = "https://api.emerald-ems.com.au/api/v1/customer/sign-in"

        payload = {
            "app_version": "2.5.3",
            "device_name": "iPhone15,2",
            "device_os_version": "17.2.1",
            "device_type": "iOS",
            "email": self.email,
            "password": self.password,
        }

        headers = dict(self.COMMON_HEADERS)
        error_message = "Failed to log into Emerald API with supplied credentials"

        # Overwritten below unless the sign-in fails in a retryable way.
        cooldown = _SIGN_IN_RETRY_DELAY
        self._signed_in_as = (self.email, self.password)
        try:
            token = self._request_token(url, headers, payload, error_message)
            cooldown = _SIGN_IN_COOLDOWN
        except EmeraldAuthError:
            cooldown = _SIGN_IN_COOLDOWN
            raise
        finally:
            self._next_sign_in = time.monotonic() + cooldown

        self.token = token
        self._refused_code = None
        return True

    def _request_token(self, url, headers, payload, error_message):
        """Call the sign-in endpoint and return the token it issues"""
        body, status = self._api_request(
            "post", url, headers, error_message, payload=payload, allow_auth_error=True
        )

        token = body.get("token")
        if not token or not isinstance(token, str):
            # A 200 with no usable token is a broken response, not a rejected
            # password.
            raise EmeraldApiError(
                error_message,
                status_code=status,
                api_code=body.get("code"),
                api_message=body.get("message"),
            )
        return token

    def getAllHWS(self):
        """Interrogates the API to list out all hot water systems on the account

        :raises EmeraldApiError: the API answered with something unusable. A 401
            here means the token was refused, which is not proof the credentials
            are wrong, so this never raises EmeraldAuthError.
        :raises EmeraldConnectionError: the API could not be reached
        :raises EmeraldTimeoutError: the request did not complete in time
        """

        if not self.token:
            self.getLoginToken()

        url = "https://api.emerald-ems.com.au/api/v1/customer/property/list"
        # Copy: mutating COMMON_HEADERS would write the authorization header onto
        # the class-level dict shared by every instance.
        headers = dict(self.COMMON_HEADERS)
        headers["authorization"] = "Bearer {}".format(self.token)

        body, status = self._api_request(
            "get", url, headers, "Unable to fetch properties from Emerald API"
        )

        self.logger.debug("emeraldhws: Successfully logged into Emerald API")
        info = body.get("info", {})

        # Retrieve both property and shared_property arrays
        property_data = info.get("property", [])
        shared_property_data = info.get("shared_property", [])

        # Combine both arrays into a single list
        combined_properties = []
        if isinstance(property_data, list):
            combined_properties.extend(property_data)
        if isinstance(shared_property_data, list):
            combined_properties.extend(shared_property_data)

        with self._state_lock:
            self.properties = combined_properties

        # Check if we got valid data
        if len(combined_properties) == 0:
            # Log the full response when properties are invalid to help diagnose the issue
            self.logger.debug(
                f"emeraldhws: Poperties empty/invalid, full response: {body}"
            )
            raise EmeraldApiError(
                "No heat pumps found on account - API returned empty or invalid property list",
                status_code=status,
                api_code=body.get("code"),
                api_message=body.get("message"),
            )

    def _wait_for_properties(self, timeout=30):
        """
        Wait for properties to be populated and return a thread-safe copy.
        Blocks until properties is a non-empty list or timeout occurs.

        :param timeout: Maximum seconds to wait
        :returns: List of properties
        :raises EmeraldTimeoutError: if properties did not arrive in time
        """
        start_time = time.time()
        while time.time() - start_time < timeout:
            with self._state_lock:
                if isinstance(self.properties, list) and len(self.properties) > 0:
                    return list(self.properties)  # Return a copy
            time.sleep(0.1)  # Small delay before retry

        # Timeout - provide detailed error message
        with self._state_lock:
            final_value = self.properties
        raise EmeraldTimeoutError(
            f"Timeout waiting for properties to be populated. Current value: {type(final_value).__name__} = {final_value}"
        )

    def replaceCallback(self, update_callback):
        """Replaces the current registered update callback (if any) with the supplied"""

        self.update_callback = update_callback

    def reconnectMQTT(
        self, reason="scheduled", skip_if_connected=False, expected_client=None
    ):
        """Stops an existing MQTT connection and creates a new one
        :param reason: Reason for reconnection (scheduled, health_check, etc.)
        :param skip_if_connected: If True, do nothing when the connection came
            back while this call was waiting for the lock. Callers reconnecting
            *because* the connection is down should pass True; scheduled and
            health-check reconnects want the rebuild regardless.
        :param expected_client: The client to replace, if the problem is with one
            in particular. Does nothing if it is no longer the current client.
        """
        with self._mqtt_lock:
            # Checked under the lock: disconnect() may have run while we waited,
            # and rebuilding then would leave a live session nobody owns.
            if expected_client is not None and self.mqttClient is not expected_client:
                return

            # Re-checked under the lock: several threads can observe the same
            # disconnect and queue up here. Without this, the second one stops
            # the healthy client the first just built - and any QoS 1 publish
            # already in flight on it never gets its PUBACK.
            if skip_if_connected and self._connection_event.is_set():
                self.logger.debug(
                    "emeraldhws: awsiot: connection already restored, skipping "
                    f"reconnect (reason: {reason})"
                )
                return

            self.logger.info(
                f"emeraldhws: awsiot: Reconnecting MQTT connection (reason: {reason})"
            )

            # These mean that messages are not arriving, so an apparently live
            # connection is not worth protecting.
            self._refresh_token_for_rebuild(
                keep_connection=self._connection_event.is_set()
                and reason not in ("health_check", "resubscribe_failed")
            )
            self._stop_mqtt_client()
            self.connectMQTT()
            # Subscribe even if the broker refused us. The SDK keeps retrying and
            # holds the subscriptions in its offline queue, so they still apply if
            # a later attempt connects. subscribeAllHWS then raises the refusal.
            try:
                self.subscribeAllHWS()
            except Exception:
                self._recover_when_connected()
                raise

            self.logger.info(
                f"emeraldhws: awsiot: MQTT reconnection completed (reason: {reason})"
            )

        # Request fresh status from all HWS via MQTT (like the official app does)
        self._request_status_updates_safe(again=True)

    def _recover_when_connected(self):
        """Arrange a status refresh after a rebuild that failed to subscribe.

        The new client is left running and may connect at any time, but the
        rebuild is about to raise and will not be there to follow it up.
        """
        # Under the lock, so that a connection is either seen here or sees the flag
        with self._session_lock:
            if not self._connection_event.is_set():
                self._restore_on_connect = True
                return

        # Only a refresh, not a full restore: that rebuilds the client if it
        # fails, which could go round in circles. In a background thread, as
        # _mqtt_lock is held here and the refresh's workers need it.
        threading.Thread(
            target=self._request_status_updates_safe,
            kwargs={"again": True},
            name="emeraldhws-refresh-after-rebuild",
            daemon=True,
        ).start()

    def _refresh_token_for_rebuild(self, keep_connection):
        """Get a fresh token before the MQTT client is torn down and rebuilt.

        The token is baked into the client when it is built. Raising from here
        leaves the existing client running.

        :param keep_connection: whether the current connection is worth more than
            a rebuild with the token we already have
        :raises EmeraldError: no new token, and rebuilding with the current one
            would be pointless or would risk a working connection
        """
        token_refused = self._refused_code is not None
        if not keep_connection and self.token and time.monotonic() < self._next_sign_in:
            if token_refused:
                raise EmeraldConnectionError(
                    "The MQTT broker refused the connection, and it is too soon "
                    "to sign in again"
                )
            return

        try:
            self.getLoginToken()
        except EmeraldError as e:
            if isinstance(e, EmeraldAuthError):
                self._notify_auth_error(e)
            if keep_connection or token_refused or not self.token:
                raise
            # The token may well still be good, so an outage of the sign-in API
            # alone should not keep us offline.
            self.logger.warning(
                "emeraldhws: awsiot: Sign-in failed, reconnecting with the "
                f"existing token: {e}"
            )

    def _notify_auth_error(self, error):
        """Tell the caller the credentials were rejected, if they asked to know.

        Only on an HTTP 401/403. The weaker body-code evidence has been seen with
        valid credentials during Emerald's own outages.
        """
        callback = self.auth_error_callback
        if callback is None or error.auth_evidence != "http_status":
            return

        def notify():
            try:
                callback(error)
            except Exception:
                self.logger.exception("emeraldhws: auth_error_callback failed")

        # On its own thread because _mqtt_lock is held here, and the natural
        # response to this is to call disconnect(), which needs it.
        threading.Thread(
            target=notify, name="emeraldhws-auth-error", daemon=True
        ).start()

    def _stop_mqtt_client(self):
        """Stop and discard the MQTT client, if any. Call with _mqtt_lock held.

        stop() only starts the shutdown. There is no need to wait for it: ending
        the session here makes any further events from this client ignored, and
        the next client has its own client ID.
        """
        client = self.mqttClient
        if client is None:
            return

        with self._session_lock:
            self._mqtt_session = None
            self.mqttClient = None
            self._connection_event.clear()

        try:
            client.stop()
        except Exception as e:
            self.logger.warning(f"emeraldhws: awsiot: Error stopping MQTT client: {e}")

    def _for_session(self, session, handler):
        """Wrap a client callback so it only runs while its client is current"""

        def callback(*args, **kwargs):
            with self._session_lock:
                if self._mqtt_session is session:
                    handler(*args, **kwargs)

        return callback

    def _ensure_mqtt_connected(self, reason, allow_reconnect=True, timeout=5):
        """Ensures the MQTT connection is live before an operation is published.

        Without this, a publish issued while disconnected goes into the mqtt5
        client's offline queue. At QoS 1 the future only resolves on a PUBACK,
        so the caller blocks for the full result() timeout and is told the
        command failed - but awscrt's default offline queue behaviour
        (FAIL_QOS0_PUBLISH_ON_DISCONNECT) re-queues un-acked QoS 1 publishes
        for retransmission, so the command can still be delivered much later,
        long after the caller gave up on it.

        Must be called with no lock held: reconnectMQTT takes self._mqtt_lock
        and can hold it for some time while the new connection is established.

        :param reason: Reason for reconnection, passed through to reconnectMQTT
        :param allow_reconnect: Whether a down connection should trigger a
            reconnect. Pass False on paths that are reachable from within
            reconnectMQTT itself, to avoid re-entering it.
        :param timeout: Seconds to wait for the connection to come up, both
            before and after any reconnect
        :raises EmeraldConnectionError: if the connection is not live in time
        """
        if self._connection_event.is_set():
            return

        # Give the SDK's own auto-reconnect a chance first. A transient drop
        # clears _connection_event, but awscrt is already reconnecting with
        # backoff and usually recovers within seconds. Tearing the client down
        # here would abort that and force a full rebuild (sign-in, websocket,
        # re-subscribe every topic) for a blip that would have healed itself.
        if self._connection_event.wait(timeout=timeout):
            return

        if not allow_reconnect:
            raise EmeraldConnectionError("MQTT connection unavailable")

        self.logger.info(
            "emeraldhws: awsiot: connection still down after "
            f"{timeout}s, reconnecting before publish (reason: {reason})"
        )
        try:
            self.reconnectMQTT(reason=reason, skip_if_connected=True)
        except EmeraldAuthError as e:
            # Callers may treat this type as "ask the user for a new password",
            # which a control command is not the place to decide.
            raise EmeraldConnectionError(f"Unable to reconnect to MQTT: {e}") from e
        except EmeraldError:
            raise
        except Exception as e:
            # Likely during the outage that got us here. Don't leak awscrt
            # types to callers.
            raise EmeraldConnectionError(f"Unable to reconnect to MQTT: {e}") from e

        if not self._connection_event.wait(timeout=timeout):
            raise EmeraldConnectionError("MQTT connection unavailable")

    def _request_status_updates_safe(self, again=False):
        """Request status updates from all HWS, logging any failures.

        Best-effort by design: several separate paths call this (initial connect,
        reconnectMQTT, and _restore_after_reconnect), so it must never raise into
        any of them, and it must tolerate being called while another refresh is
        already running.

        The non-blocking lock is what makes that safe. It is a plain Lock, not
        an RLock, on purpose: if a refresh ever leads back here, failing the
        acquire makes the nested call a no-op instead of letting it recurse.
        Skipping is correct: the refresh already in flight covers the same
        devices.

        :param again: Pass True after resubscribing. A refresh already in flight
            may have asked before we were subscribed and so lost the answers, so
            have it ask again rather than relying on it.
        """
        if again:
            self._status_refresh_again.set()

        while True:
            with _try_acquire(self._status_refresh_lock) as acquired:
                if not acquired:
                    self.logger.debug(
                        "emeraldhws: awsiot: Status refresh already in progress, skipping"
                    )
                    return
                self._status_refresh_again.clear()
                self._refresh_status()

            # Checked after releasing the lock: a caller sets this before trying
            # the lock, so if it found the lock taken we are certain to see it.
            if not self._status_refresh_again.is_set():
                return

    def _refresh_status(self):
        """Do one status refresh. Call with _status_refresh_lock held."""
        try:
            # connect() releases _connect_lock before its refresh, so a
            # disconnect() can land in between and pull the client out from
            # under us. Nothing to ask, and no client to ask over.
            if self.mqttClient is None or not self._setup_complete:
                self.logger.debug(
                    "emeraldhws: awsiot: Skipping status refresh, MQTT setup not complete"
                )
                return
            self.requestAllStatusUpdates()
        except Exception as e:
            # Traceback included: this swallows the only view callers get
            # of a fan-out failure, and the interesting ones are
            # intermittent. Stays at warning rather than logger.exception's
            # error - the refresh is best-effort and the client is fine.
            self.logger.warning(
                f"emeraldhws: awsiot: Failed to request status updates: {e}",
                exc_info=True,
            )

    def connectMQTT(self):
        """Establishes a connection to Amazon IOT core's MQTT service"""
        with self._mqtt_lock:
            # If already connected, skip
            if self.mqttClient is not None:
                self.logger.debug(
                    "emeraldhws: awsiot: MQTT client already exists, skipping connection"
                )
                return

            # Clear the connection event before starting new connection
            self._connection_event.clear()

            if not self.token:
                self.getLoginToken()

            # Authenticates the way the Emerald app does: an AWS IoT custom
            # authorizer that accepts the sign-in token. The builder puts the
            # token in the MQTT username unescaped, hence quote(). The SDK's own
            # auto-reconnect replays this same token, so if it expires the broker
            # refuses us until _refresh_refused_connection builds a new client.
            session = object()
            client = mqtt5_client_builder.websockets_with_custom_authorizer(
                endpoint=self.MQTT_HOST,
                auth_authorizer_name=self.MQTT_AUTHORIZER_NAME,
                auth_token_key_name="token",
                auth_token_value=quote(self.token, safe=""),
                client_id=f"app_android_{uuid.uuid4().hex[:8]}",
                on_lifecycle_connection_success=self._for_session(
                    session, self.on_lifecycle_connection_success
                ),
                on_lifecycle_stopped=self._for_session(
                    session, self.on_lifecycle_stopped
                ),
                on_lifecycle_attempting_connect=self._for_session(
                    session, self.on_lifecycle_attempting_connect
                ),
                on_lifecycle_disconnection=self._for_session(
                    session, self.on_lifecycle_disconnection
                ),
                on_lifecycle_connection_failure=self._for_session(
                    session, self.on_lifecycle_connection_failure
                ),
                on_publish_received=self.mqttCallback,
                # The aws-crt default is 20 minutes, which means a half-open
                # socket can go undetected for that long. AWS IoT accepts
                # 30-1200 seconds; 60 gets a dead socket noticed in ~60-90s.
                keep_alive_interval_sec=60,
                # Skip aws-crt's IoT usage-metrics path: it only reports the SDK
                # name and version, and building it breaks outright when two
                # awscrt versions are loaded at once. Supported since awsiotsdk
                # 1.24.0. See tests/test_native_bindings.py for the full rationale.
                enable_metrics_collection=False,
            )

            # Set before start() so that no event from this client is missed
            with self._session_lock:
                self._mqtt_session = session
                self._restore_on_connect = False
                self._refused_code = None
                self._connection_event.clear()
                self.mqttClient = client
            client.start()

            # Block until connected, refused, or 30 seconds have passed
            for _ in range(60):
                if self._connection_event.wait(timeout=0.5):
                    return
                if self._refused_code is not None:
                    self.logger.warning(
                        "emeraldhws: awsiot: Connection refused by the broker: "
                        f"{self._refused_code!r}"
                    )
                    return
            self.logger.warning(
                "emeraldhws: awsiot: Connection establishment timed out after 30 seconds"
            )
            # Continue anyway - the connection may still succeed asynchronously

    def mqttDecodeUpdate(self, topic, payload):
        """Attempt to decode a received MQTT message and direct appropriately
        :param topic: MQTT topic
        :param payload: MQTT payload
        """
        json_payload = json.loads(payload.decode("utf-8"))
        hws_id = topic.split("/")[-1]

        command = json_payload[0].get("command")
        if command is not None:
            if command == "upload_status" or command == "comp_query":
                for key in json_payload[1]:
                    self.updateHWSState(hws_id, key, json_payload[1][key])
            elif command == "update_hour_energy":
                self._updateEnergyUsage(hws_id, json_payload[1])

    def mqttCallback(self, publish_packet_data):
        """Calls decode update for received message"""
        publish_packet = publish_packet_data.publish_packet
        assert isinstance(publish_packet, mqtt5.PublishPacket)
        self.logger.debug(
            "emeraldhws: awsiot: Received message from MQTT topic {}: {}".format(
                publish_packet.topic, publish_packet.payload
            )
        )
        self.last_message_time = time.time()  # Update the last message time
        self.mqttDecodeUpdate(publish_packet.topic, publish_packet.payload)

    def on_lifecycle_connection_success(
        self, lifecycle_connect_success_data: mqtt5.LifecycleConnectSuccessData
    ):
        """Record that we are connected, and restore subscriptions on a reconnect"""
        self.logger.debug("emeraldhws: awsiot: connection succeeded")
        # Reset failure counter and update connection state
        self.consecutive_failures = 0
        self.connection_state = "connected"
        self._refused_code = None
        self._connection_count += 1
        # Signal that connection is established
        self._connection_event.set()

        # Whoever built this client subscribes after its first connection, unless
        # it has given up waiting. Any later connection is the SDK reconnecting by
        # itself, which nobody else sees.
        if not self._restore_on_connect:
            self._restore_on_connect = True
            return

        self.logger.info("emeraldhws: awsiot: reconnected, restoring subscriptions")
        # In a background thread: this waits for replies from the broker, which
        # cannot arrive while the client's callback is blocked.
        threading.Thread(
            target=self._restore_after_reconnect,
            args=(self.mqttClient,),
            name="emeraldhws-restore-after-reconnect",
            daemon=True,
        ).start()

    def _restore_after_reconnect(self, client):
        """Resubscribe and refresh status after the SDK reconnected by itself.

        Every connection starts a clean session, so the broker has forgotten our
        subscriptions. Without this, commands still work but no status arrives
        until the health check rebuilds the client.

        Best-effort: runs on its own thread, so failures are logged, not raised.

        :param client: the client that reconnected
        """
        connection = self._connection_count
        try:
            properties_list = self._wait_for_properties()
            with self._mqtt_lock:
                # Stopped or replaced meanwhile. Subscribing now would bring back
                # a connection that disconnect() closed.
                if client is None or self.mqttClient is not client:
                    return
                pending = self._send_all_subscriptions(properties_list)
            # Outside the lock, so that commands are not held up
            self._wait_for_all_subscriptions(pending)
        except Exception as e:
            self.logger.warning(
                f"emeraldhws: awsiot: Failed to resubscribe after reconnecting: {e}"
            )
            self._rebuild_after_failed_restore(client, connection)
            return

        # Also covers anything the devices reported while we were not subscribed
        self._request_status_updates_safe(again=True)

    def _rebuild_after_failed_restore(self, client, connection):
        """Replace a client that is connected but could not be resubscribed.

        :param client: the client that reconnected
        :param connection: _connection_count when the restore began
        """
        # If the connection was lost again, the next one gets its own restore
        if not self._connection_event.is_set() or self._connection_count != connection:
            return

        try:
            self.reconnectMQTT(reason="resubscribe_failed", expected_client=client)
        except Exception as e:
            self.logger.warning(
                "emeraldhws: awsiot: Failed to rebuild the connection after "
                f"resubscribing failed: {e}"
            )

    def on_lifecycle_connection_failure(
        self, lifecycle_connection_failure: mqtt5.LifecycleConnectFailureData
    ):
        """Log message when connection failed"""
        error = lifecycle_connection_failure.exception
        error_code = getattr(error, "code", "unknown")
        error_name = getattr(error, "name", "unknown")
        error_message = str(error)

        # Update connection state and increment failure counter
        self.connection_state = "failed"
        self.consecutive_failures += 1

        # Log at INFO level since this is important for troubleshooting
        self.logger.info(
            f"emeraldhws: awsiot: connection failed - Error: {error_name} (code: {error_code}), Message: {error_message}"
        )

        # Log additional error details if available
        if hasattr(error, "__dict__"):
            self.logger.debug(f"emeraldhws: awsiot: error details: {error.__dict__}")

        # If there's a CONNACK packet available, log its details too
        if (
            hasattr(lifecycle_connection_failure, "connack_packet")
            and lifecycle_connection_failure.connack_packet
        ):
            connack = lifecycle_connection_failure.connack_packet
            reason_code = getattr(connack, "reason_code", "unknown")
            reason_string = getattr(connack, "reason_string", "")
            if reason_string:
                self.logger.info(
                    f"emeraldhws: awsiot: MQTT CONNACK reason: {reason_code} - {reason_string}"
                )
            else:
                self.logger.info(
                    f"emeraldhws: awsiot: MQTT CONNACK reason code: {reason_code}"
                )

            # Log all CONNACK properties if available
            if hasattr(connack, "__dict__"):
                self.logger.debug(
                    f"emeraldhws: awsiot: CONNACK details: {connack.__dict__}"
                )

            if reason_code in _MQTT_REFUSED_CODES:
                self._refused_code = reason_code
                # In a background thread: rebuilding waits for this client to
                # stop, which cannot happen while its callback is blocked.
                threading.Thread(
                    target=self._refresh_refused_connection,
                    args=(self.mqttClient,),
                    name="emeraldhws-auth-refresh",
                    daemon=True,
                ).start()
        else:
            self.logger.debug(
                "emeraldhws: awsiot: no CONNACK packet available in failure data"
            )

        # Log the exception data structure itself for deeper debugging
        if hasattr(lifecycle_connection_failure, "__dict__"):
            self.logger.debug(
                f"emeraldhws: awsiot: failure data: {lifecycle_connection_failure.__dict__}"
            )

        return

    def _refresh_refused_connection(self, client):
        """Sign in again and rebuild the MQTT client after the broker refused it.

        Best-effort: runs on its own thread, so failures are logged, not raised.
        The SDK keeps retrying the old client meanwhile, and its next refusal
        after the cooldown brings us back here.

        :param client: the client that was refused
        """
        with _try_acquire(self._auth_refresh_lock) as acquired:
            # No client means disconnect() got in first; don't resurrect it.
            if not acquired or client is None:
                return

            if time.monotonic() < self._next_sign_in:
                self.logger.debug(
                    "emeraldhws: awsiot: connection refused, but signed in too "
                    "recently to try again yet"
                )
                return

            # _mqtt_lock must not be held here: reconnectMQTT finishes with a
            # status refresh whose worker threads need it.
            try:
                self.reconnectMQTT(
                    reason="auth_refused",
                    skip_if_connected=True,
                    expected_client=client,
                )
            except Exception as e:
                self.logger.warning(
                    "emeraldhws: awsiot: Failed to reconnect after the broker "
                    f"refused the connection: {e}"
                )

    def on_lifecycle_stopped(self, lifecycle_stopped_data: mqtt5.LifecycleStoppedData):
        """Log message when stopped"""
        self.logger.debug("emeraldhws: awsiot: stopped")
        # Clear connection event when stopped
        self._connection_event.clear()
        return

    def on_lifecycle_disconnection(
        self, lifecycle_disconnect_data: mqtt5.LifecycleDisconnectData
    ):
        """Log message when disconnected"""
        # Extract disconnect reason if available
        reason = "unknown reason"
        if (
            hasattr(lifecycle_disconnect_data, "disconnect_packet")
            and lifecycle_disconnect_data.disconnect_packet
        ):
            disconnect_packet = lifecycle_disconnect_data.disconnect_packet
            reason_code = getattr(disconnect_packet, "reason_code", "unknown")
            reason_string = getattr(disconnect_packet, "reason_string", "")
            reason = f"reason code: {reason_code}" + (
                f" - {reason_string}" if reason_string else ""
            )

            # Log full disconnect packet details at debug level
            if hasattr(disconnect_packet, "__dict__"):
                self.logger.debug(
                    f"emeraldhws: awsiot: disconnect packet details: {disconnect_packet.__dict__}"
                )
        else:
            # Log the disconnect data structure if no packet available
            if hasattr(lifecycle_disconnect_data, "__dict__"):
                self.logger.debug(
                    f"emeraldhws: awsiot: disconnect data: {lifecycle_disconnect_data.__dict__}"
                )

        # Often the only clue, as a dropped socket comes with no packet
        error = getattr(lifecycle_disconnect_data, "exception", None)
        self.logger.info(f"emeraldhws: awsiot: disconnected - {reason}, error: {error}")

        # Do NOT set _setup_complete = False here. The AWS IoT SDK handles
        # transient disconnections automatically, and we resubscribe once it is
        # back (see on_lifecycle_connection_success).
        # Setting _setup_complete = False would cause getFullStatus/listHWS to
        # call connect(), creating a competing MQTT connection and duplicate timers.
        # Clearing _connection_event is what makes the publish paths notice: they
        # gate on it via _ensure_mqtt_connected rather than on _setup_complete.
        self._connection_event.clear()
        return

    def on_lifecycle_attempting_connect(
        self, lifecycle_attempting_connect_data: mqtt5.LifecycleAttemptingConnectData
    ):
        """Log message when attempting connect"""
        self.logger.debug("emeraldhws: awsiot: attempting to connect")
        return

    def scheduled_reconnect(self):
        """Periodic MQTT reconnect - called by timer and reschedules itself"""
        if not self._setup_complete:
            # disconnect() ran while an earlier firing was re-arming this timer
            return

        try:
            self.reconnectMQTT(reason="scheduled")
        except Exception as e:
            # Must not propagate: it would skip the reschedule below and this
            # process would then never reconnect again for its whole lifetime.
            self.logger.warning(
                f"emeraldhws: awsiot: Scheduled reconnect failed, will retry "
                f"at the next interval: {e}"
            )

        # Reschedule for next time
        if self.connection_timeout > 0:
            self.reconnect_timer = threading.Timer(
                self.connection_timeout, self.scheduled_reconnect
            )
            self.reconnect_timer.daemon = True
            self.reconnect_timer.start()

    def check_connection_health(self):
        """Check if we've received any messages recently, reconnect if not
        Called by timer and reschedules itself
        """
        if not self._setup_complete:
            # disconnect() ran while an earlier firing was re-arming this timer
            return

        if self.last_message_time is None:
            # No messages received yet, don't reconnect
            self.logger.debug(
                "emeraldhws: awsiot: Health check - No messages received yet"
            )
        else:
            current_time = time.time()
            time_since_last_message = current_time - self.last_message_time
            minutes_since_last = time_since_last_message / 60.0

            if time_since_last_message > self.health_check_interval:
                # This is an INFO level log because it's an important event
                self.logger.info(
                    f"emeraldhws: awsiot: No messages received for {minutes_since_last:.1f} minutes, reconnecting"
                )

                # If we're in a failed state, apply exponential backoff by delaying the next check
                if self.connection_state == "failed" and self.consecutive_failures > 0:
                    backoff_seconds = min(
                        2 ** (self.consecutive_failures - 1), self.max_backoff_seconds
                    )
                    self.logger.info(
                        f"emeraldhws: awsiot: Connection in failed state, delaying next health check by {backoff_seconds} seconds (attempt {self.consecutive_failures})"
                    )
                    # Reschedule with backoff instead of blocking the timer thread
                    if self.health_check_interval > 0:
                        self.health_check_timer = threading.Timer(
                            backoff_seconds, self.check_connection_health
                        )
                        self.health_check_timer.daemon = True
                        self.health_check_timer.start()
                    return

                try:
                    self.reconnectMQTT(reason="health_check")
                except Exception as e:
                    # As in scheduled_reconnect: swallow so the reschedule at
                    # the end of this method always runs.
                    self.logger.warning(
                        f"emeraldhws: awsiot: Health check reconnect failed, "
                        f"will retry at the next interval: {e}"
                    )
            else:
                # This is a DEBUG level log to avoid cluttering logs
                self.logger.debug(
                    f"emeraldhws: awsiot: Health check - Last message received {minutes_since_last:.1f} minutes ago"
                )

        # Always reschedule next health check
        if self.health_check_interval > 0:
            self.health_check_timer = threading.Timer(
                self.health_check_interval, self.check_connection_health
            )
            self.health_check_timer.daemon = True
            self.health_check_timer.start()

    def updateHWSState(self, id, key, value):
        """Updates the specified value for the supplied key in the HWS id specified
        :param id: ID of the HWS
        :param key: key to update (eg temp_current)
        :param value: value to set
        """

        with self._state_lock:
            for properties in self.properties:
                heat_pumps = properties.get("heat_pump", [])
                for heat_pump in heat_pumps:
                    if heat_pump["id"] == id:
                        heat_pump["last_state"][key] = value

        # Call callback AFTER releasing lock to avoid potential deadlocks
        if self.update_callback is not None:
            self.update_callback()

    def _updateEnergyUsage(self, id, energy_data):
        """Updates energy consumption data from MQTT update_hour_energy messages
        :param id: ID of the HWS
        :param energy_data: Energy data dictionary from MQTT message
        """
        start_time = energy_data["start_time"]
        current_hour_energy = energy_data["data"]
        date_key = start_time.split(" ")[0]  # Extract date part
        month_key = date_key[:7]  # Extract month part

        with self._state_lock:
            for properties in self.properties:
                for heat_pump in properties["heat_pump"]:
                    if heat_pump["id"] == id:
                        # Get or create consumption data, treating null/malformed/non-object
                        # consumption_data as no data
                        consumption = {
                            **self._defaultConsumption(),
                            **self._parseConsumption(heat_pump),
                        }

                        # Update current hour and timestamp
                        consumption["current_hour"] = current_hour_energy
                        consumption["last_data_at"] = start_time
                        consumption["past_seven_days"][date_key] = (
                            consumption["past_seven_days"].get(date_key, 0)
                            + current_hour_energy
                        )

                        # Keep only last 7 days
                        if len(consumption["past_seven_days"]) > 7:
                            sorted_dates = sorted(consumption["past_seven_days"])
                            for old_date in sorted_dates[:-7]:
                                del consumption["past_seven_days"][old_date]

                        # Update monthly consumption
                        consumption["monthly_consumption"][month_key] = (
                            consumption["monthly_consumption"].get(month_key, 0)
                            + current_hour_energy
                        )

                        # Save back to heat pump
                        heat_pump["consumption_data"] = json.dumps(consumption)
                        break

        if self.update_callback:
            self.update_callback()

    def subscribeForUpdates(self, id):
        """Subscribes to the MQTT topics for the supplied HWS
        :param id: The UUID of the requested HWS
        """
        with self._mqtt_lock:
            self._wait_for_subscription(id, self._send_subscription(id))

    def _send_subscription(self, id):
        """Issue the subscription for a HWS, returning a future for the result"""
        with self._mqtt_lock:
            retry = 0
            while not self.mqttClient:
                self.connectMQTT()
                if retry >= 3:
                    raise EmeraldConnectionError(
                        "MQTT client not connected after multiple attempts"
                    )
                retry += 1

            mqtt_topic = "ep/heat_pump/from_gw/{}".format(id)
            subscribe_future = self.mqttClient.subscribe(
                subscribe_packet=mqtt5.SubscribePacket(
                    subscriptions=[
                        mqtt5.Subscription(
                            topic_filter=mqtt_topic, qos=mqtt5.QoS.AT_LEAST_ONCE
                        )
                    ]
                )
            )

            return subscribe_future

    def _wait_for_subscription(self, id, subscribe_future, timeout=20):
        """Wait for the broker to acknowledge a subscription"""
        try:
            suback = subscribe_future.result(timeout)
        except (FuturesTimeoutError, TimeoutError) as e:
            raise EmeraldTimeoutError(
                f"Timed out subscribing to updates for HWS {id}"
            ) from e
        except Exception as e:
            raise EmeraldConnectionError(
                f"Failed to subscribe to updates for HWS {id}: {e}"
            ) from e

        # The broker can acknowledge a subscription and still refuse it
        for code in getattr(suback, "reason_codes", None) or []:
            if code is not None and code >= 128:
                self.logger.warning(
                    "emeraldhws: awsiot: The broker refused the subscription for "
                    f"HWS {id}: {code!r}"
                )

    def getFullStatus(self, id):
        """Returns a dict with the full status of the specified HWS
        :param id: UUID of the HWS to get the status for
        """

        if not self._setup_complete:
            self.connect()

        return self._find_hws(id)

    def _find_hws(self, id):
        """The details we hold for a HWS, or None. Never connects."""
        with self._state_lock:
            for properties in self.properties:
                heat_pumps = properties.get("heat_pump", [])
                for heat_pump in heat_pumps:
                    if heat_pump["id"] == id:
                        return heat_pump
        return None

    def sendControlMessage(self, id, payload):
        """Sends a message via MQTT to the HWS
        :param id: The UUID of the requested HWS
        :param payload: JSON payload to send eg {"switch":1}
        """

        # getFullStatus performs the cold-start connect() if needed
        hwsdetail = self.getFullStatus(id)
        if not hwsdetail:
            raise EmeraldError(f"Unable to find HWS with ID {id}")

        msg = [
            {
                "device_id": id,
                "namespace": "business",
                "direction": "app2gw",
                "property_id": hwsdetail.get("property_id"),
                "command": "control",
                "hw_id": hwsdetail.get("mac_address"),
                "msg_id": "{}".format(random.randint(100, 9999)),
            },
            payload,
        ]
        mqtt_topic = "ep/heat_pump/to_gw/{}".format(id)

        # Must run outside self._mqtt_lock - it may reconnect, which takes it
        self._ensure_mqtt_connected(reason="control_message")

        with self._mqtt_lock:
            if not self.mqttClient:
                raise EmeraldConnectionError("MQTT client not connected")
            publish_future = self.mqttClient.publish(
                mqtt5.PublishPacket(
                    topic=mqtt_topic,
                    payload=json.dumps(msg),
                    qos=mqtt5.QoS.AT_LEAST_ONCE,
                )
            )

        # Wait for publish to complete outside the lock
        try:
            publish_future.result(20)  # 20 seconds
        except (FuturesTimeoutError, TimeoutError) as e:
            raise EmeraldTimeoutError(
                f"Timed out publishing control message to HWS {id}"
            ) from e
        except Exception as e:
            raise EmeraldConnectionError(
                f"Failed to publish control message to HWS {id}: {e}"
            ) from e

    def turnOn(self, id):
        """Turns the specified HWS on
        :param id: The UUID of the HWS to turn on
        """
        self.logger.debug("emeraldhws: Sending control message: turn on")
        self.sendControlMessage(id, {"switch": 1})

    def turnOff(self, id):
        """Turns the specified HWS off
        :param id: The UUID of the HWS to turn off
        """
        self.logger.debug("emeraldhws: Sending control message: turn off")
        self.sendControlMessage(id, {"switch": 0})

    def setNormalMode(self, id):
        """Sets the specified HWS to normal (not Boost or Quiet) mode
        :param id: The UUID of the HWS to set to normal mode
        """
        self.logger.debug("emeraldhws: Sending control message: normal mode")
        self.sendControlMessage(id, {"mode": 1})

    def setBoostMode(self, id):
        """Sets the specified HWS to boost (high power) mode
        :param id: The UUID of the HWS to set to boost mode
        """
        self.logger.debug("emeraldhws: Sending control message: boost mode")
        self.sendControlMessage(id, {"mode": 0})

    def setQuietMode(self, id):
        """Sets the specified HWS to quiet (low power) mode
        :param id: The UUID of the HWS to set to quiet mode
        """
        self.logger.debug("emeraldhws: Sending control message: quiet mode")
        self.sendControlMessage(id, {"mode": 2})

    def isOn(self, id):
        """Returns true if the specified HWS is currently on
        :param id: The UUID of the HWS to query
        """
        full_status = self.getFullStatus(id)
        if full_status and full_status.get("last_state"):
            switch_status = full_status.get("last_state").get("switch")
            return switch_status == 1 or switch_status == "on"
        return False

    def isHeating(self, id):
        """Returns true if the specified HWS is currently heating
        :param id: The UUID of the HWS to query
        """
        full_status = self.getFullStatus(id)
        if full_status:
            # Try to get work_state from last_state (updated via MQTT)
            if full_status.get("last_state") and "work_state" in full_status.get(
                "last_state"
            ):
                work_state = full_status.get("last_state").get("work_state")
                # work_state: 0=off/idle, 1=actively heating, 2=on but not heating
                return work_state == 1

            # Fallback to device_operation_status if work_state not available yet
            # (e.g., before first MQTT update after initialisation)
            heating_status = full_status.get("device_operation_status")
            return heating_status == 1

        return False

    @staticmethod
    def _defaultConsumption():
        """Returns a fresh, empty consumption_data structure."""
        return {
            "current_hour": 0,
            "last_data_at": "",
            "past_seven_days": {},
            "monthly_consumption": {},
        }

    @staticmethod
    def _parseConsumption(full_status):
        """Parses the consumption_data field, treating null/empty/malformed/non-object as no data
        :param full_status: The full status dict for an HWS
        :returns: Parsed consumption dict, or {} when no usable data is present
        """
        raw = full_status.get("consumption_data")
        if isinstance(raw, dict):
            # Already-parsed structure; copy so normalization stays non-destructive
            parsed = dict(raw)
        else:
            try:
                parsed = json.loads(raw or "{}")
            except (ValueError, TypeError):
                return {}
            if not isinstance(parsed, dict):
                return {}

        # Normalize the nested containers consumers iterate over so a malformed
        # payload (e.g. a list where a dict is expected) can't crash the getters
        for key in ("past_seven_days", "monthly_consumption"):
            if key in parsed and not isinstance(parsed[key], dict):
                parsed[key] = {}
        return parsed

    def getHourlyEnergyUsage(self, id):
        """Returns energy usage as reported by heater for the previous hour in kWh
        :param id: The UUID of the HWS to query
        """
        full_status = self.getFullStatus(id)
        if not full_status:
            return None

        consumption = self._parseConsumption(full_status)
        return consumption.get("current_hour")

    def getDailyEnergyUsage(self, id):
        """Returns today's cumulative energy usage in kWh if available, otherwise None
        :param id: The UUID of the HWS to query
        :returns: Today's energy usage or None if no data received for current day yet
        """
        full_status = self.getFullStatus(id)
        if not full_status:
            return None

        consumption = self._parseConsumption(full_status)
        today = datetime.now().strftime("%Y-%m-%d")
        return consumption.get("past_seven_days", {}).get(today)

    def getWeeklyEnergyUsage(self, id):
        """Returns total cumulative energy usage for the past 7 days in kWh
        :param id: The UUID of the HWS to query
        """
        full_status = self.getFullStatus(id)
        if not full_status:
            return None

        consumption = self._parseConsumption(full_status)
        return sum(consumption.get("past_seven_days", {}).values())

    def getMonthlyEnergyUsage(self, id):
        """Returns current month's cumulative energy usage in kWh if available, otherwise None
        :param id: The UUID of the HWS to query
        """
        full_status = self.getFullStatus(id)
        if not full_status:
            return None

        consumption = self._parseConsumption(full_status)
        current_month = datetime.now().strftime("%Y-%m")
        return consumption.get("monthly_consumption", {}).get(current_month)

    def getHistoricalConsumption(self, id):
        """Returns the full consumption data structure or None if unavailable
        :param id: The UUID of the HWS to query
        """
        full_status = self.getFullStatus(id)
        if not full_status:
            return None

        return self._parseConsumption(full_status)

    def currentMode(self, id):
        """Returns an integer specifying the current mode (0==boost, 1==normal, 2==quiet)
        :param id: The UUID of the HWS to query
        """
        full_status = self.getFullStatus(id)
        if full_status and full_status.get("last_state"):
            mode_status = full_status.get("last_state").get("mode")
            return mode_status
        return None

    def getInfo(self, id):
        """Returns identifying details for the specified HWS
        :param id: The UUID of the HWS to query
        """
        full_status = self.getFullStatus(id)
        if full_status:
            return {
                "id": id,
                "serial_number": full_status.get("serial_number"),
                "brand": full_status.get("brand"),
                "hw_version": full_status.get("hw_version"),
                "soft_version": full_status.get("soft_version"),
            }
        return None

    def listHWS(self):
        """Returns a list of UUIDs of all discovered HWS"""
        if not self._setup_complete:
            self.connect()

        properties_list = self._wait_for_properties()
        hws = []

        for properties in properties_list:
            heat_pumps = properties.get("heat_pump", [])
            for heat_pump in heat_pumps:
                hws.append(heat_pump["id"])

        return hws

    def subscribeAllHWS(self):
        """Subscribes to updates from all detected HWS"""

        properties_list = self._wait_for_properties()
        with self._mqtt_lock:
            pending = self._send_all_subscriptions(properties_list)

            if self._refused_code is not None:
                raise self._refused_error()

            self._wait_for_all_subscriptions(pending)

    def _send_all_subscriptions(self, properties_list):
        """Issue the subscription for every HWS, without waiting on any.

        If we are not connected yet they stay queued in the SDK, so one that
        times out must not stop the others from being queued too.

        :returns: List of (HWS id, future for the result)
        """
        return [
            (hws.get("id"), self._send_subscription(hws.get("id")))
            for property in properties_list
            for hws in property.get("heat_pump") or []
        ]

    def _wait_for_all_subscriptions(self, pending):
        """Wait up to 20 seconds in total for the broker to acknowledge them all"""
        deadline = time.monotonic() + 20
        for id, subscribe_future in pending:
            self._wait_for_subscription(
                id, subscribe_future, max(0, deadline - time.monotonic())
            )

    def _refused_error(self):
        """The error to raise when the broker has refused the current token"""
        return EmeraldConnectionError(
            f"The MQTT broker refused the connection: {self._refused_code!r}"
        )

    def requestStatusUpdate(self, id):
        """Sends a comp_query MQTT message to request the HWS to report its full current status.
        This is what the official Emerald app does to get an immediate status update.
        :param id: The UUID of the requested HWS
        """
        # getFullStatus performs the cold-start connect() if needed
        self._send_status_query(id, self.getFullStatus(id))

    def _query_status_if_connected(self, id):
        """As requestStatusUpdate, but never connects.

        For refreshes, which run in the background: disconnect() can land while
        one is under way, and connecting then would leave a live session that
        nobody owns.
        """
        if not self._setup_complete:
            raise EmeraldConnectionError("MQTT client not connected")
        self._send_status_query(id, self._find_hws(id))

    def _send_status_query(self, id, hwsdetail):
        """Publish a comp_query to a HWS and wait for it to be accepted"""
        if not hwsdetail:
            raise EmeraldError(f"Unable to find HWS with ID {id}")

        msg = [
            {
                "msg_id": "{}".format(random.randint(100, 9999)),
                "namespace": "business",
                "direction": "app2gw",
                "command": "comp_query",
                "property_id": hwsdetail.get("property_id"),
                "device_id": id,
                "hw_id": hwsdetail.get("mac_address"),
            },
            {},
        ]
        mqtt_topic = "ep/heat_pump/to_gw/{}".format(id)

        # allow_reconnect=False: reconnectMQTT calls _request_status_updates_safe,
        # which reaches this method, so reconnecting here would re-enter it -
        # and requestAllStatusUpdates fans out over a thread pool, so every
        # worker would trigger its own reconnect.
        self._ensure_mqtt_connected(reason="status_update", allow_reconnect=False)

        with self._mqtt_lock:
            if not self.mqttClient:
                raise EmeraldConnectionError("MQTT client not connected")
            publish_future = self.mqttClient.publish(
                mqtt5.PublishPacket(
                    topic=mqtt_topic,
                    payload=json.dumps(msg),
                    qos=mqtt5.QoS.AT_LEAST_ONCE,
                )
            )

        try:
            publish_future.result(20)
        except (FuturesTimeoutError, TimeoutError) as e:
            raise EmeraldTimeoutError(
                f"Timed out requesting status update from HWS {id}"
            ) from e
        except Exception as e:
            raise EmeraldConnectionError(
                f"Failed to request status update from HWS {id}: {e}"
            ) from e
        self.logger.debug(f"emeraldhws: Sent comp_query to HWS {id}")

    def requestAllStatusUpdates(self):
        """Requests a status update from all known HWS via MQTT comp_query.

        Uses a thread pool so that a slow or blocked publish for one device
        doesn't delay queries to other devices (each can block up to 20s).
        Does not connect: a device is logged as failed if we are disconnected.
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        properties_list = self._wait_for_properties()
        hws_ids = []
        for properties in properties_list:
            for hws in properties.get("heat_pump", []):
                hws_id = hws.get("id")
                if hws_id is not None:
                    hws_ids.append(hws_id)

        if not hws_ids:
            return

        with ThreadPoolExecutor(max_workers=min(5, len(hws_ids))) as executor:
            future_to_id = {
                executor.submit(self._query_status_if_connected, hws_id): hws_id
                for hws_id in hws_ids
            }
            for future in as_completed(future_to_id):
                hws_id = future_to_id[future]
                try:
                    future.result()
                except Exception as e:
                    self.logger.warning(
                        f"emeraldhws: Failed to request status update for HWS {hws_id}: {e}"
                    )

    def connect(self):
        """Connect to the API with the supplied credentials, retrieve HWS details
        :returns: True if successful
        """
        # Use lock to ensure only one thread can connect at a time
        with self._connect_lock:
            # Double-check pattern: check again inside the lock
            if self._setup_complete:
                self.logger.debug("emeraldhws: Already connected, skipping")
                return

            # Status reads call connect() until it succeeds, so a broker that
            # keeps refusing us must not turn each of them into a sign-in.
            # Changed credentials are worth trying straight away.
            if (
                self._refused_code is not None
                and time.monotonic() < self._next_sign_in
                and self._signed_in_as == (self.email, self.password)
            ):
                raise self._refused_error()

            self.logger.debug("emeraldhws: Connecting...")
            self.getLoginToken()
            self.getAllHWS()
            try:
                self.connectMQTT()
                if self._refused_code is not None:
                    raise self._refused_error()
                self.subscribeAllHWS()
            except Exception:
                # Left running, it would retry forever with this token, and the
                # next connect() would reuse it instead of building a new one.
                with self._mqtt_lock:
                    self._stop_mqtt_client()
                raise
            self._setup_complete = True

            # Cancel any existing timers before starting new ones to prevent accumulation
            if self.reconnect_timer:
                self.reconnect_timer.cancel()
            if self.health_check_timer:
                self.health_check_timer.cancel()

            if self.connection_timeout > 0:
                self.reconnect_timer = threading.Timer(
                    self.connection_timeout, self.scheduled_reconnect
                )
                self.reconnect_timer.daemon = True
                self.reconnect_timer.start()

            if self.health_check_interval > 0:
                self.health_check_timer = threading.Timer(
                    self.health_check_interval, self.check_connection_health
                )
                self.health_check_timer.daemon = True
                self.health_check_timer.start()

        # Seed state from MQTT rather than the REST snapshot, which lags behind
        # what the device reports. Mirrors reconnectMQTT, which does the same
        # after resubscribing. Outside _connect_lock: this can take a while, and
        # other threads' connect() calls should not have to wait for it.
        self._request_status_updates_safe()

    def disconnect(self):
        """Disconnect MQTT client and cancel all background timers.
        Should be called when the integration is being unloaded to prevent
        zombie MQTT sessions from accumulating.
        """
        self.logger.info("emeraldhws: Disconnecting and cleaning up")

        # Cancel timers first to prevent them from triggering reconnects
        if self.reconnect_timer:
            self.reconnect_timer.cancel()
            self.reconnect_timer = None
        if self.health_check_timer:
            self.health_check_timer.cancel()
            self.health_check_timer = None

        # Stop MQTT client and reset connection state atomically
        with self._mqtt_lock:
            self._stop_mqtt_client()
            self._refused_code = None
            self._setup_complete = False
            self._connection_event.clear()
