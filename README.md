# emerald_hws_py
Python package for controlling Emerald Heat Pump Hot Water Systems

## Overview
This package provides an interface to control and monitor Emerald Heat Pump Hot Water Systems through their API and MQTT service.

## Installation
```bash
pip install emerald_hws
```

## Usage
```python
from emerald_hws.emeraldhws import EmeraldHWS

# Basic usage with default connection settings
client = EmeraldHWS("your_email@example.com", "your_password")
client.connect()

# List all hot water systems
hws_list = client.listHWS()
print(f"Found {len(hws_list)} hot water systems")

# Get status of first HWS
hws_id = hws_list[0]
status = client.getFullStatus(hws_id)
print(f"Current temperature: {status['last_state'].get('temp_current')}")

# Turn on the hot water system
client.turnOn(hws_id)
```

## Configuration Options

### Connection Timeout
The module will automatically reconnect to the MQTT service periodically to prevent stale connections. You can configure this timeout:

```python
# Set connection timeout to 6 hours (360 minutes)
client = EmeraldHWS("your_email@example.com", "your_password", connection_timeout_minutes=360)
```

### Health Check
The module can proactively check for message activity and reconnect if no messages have been received for a specified period:

```python
# Set health check to check every 30 minutes
client = EmeraldHWS("your_email@example.com", "your_password", health_check_minutes=30)

# Disable health check
client = EmeraldHWS("your_email@example.com", "your_password", health_check_minutes=0)
```

### Request Timeout
Each HTTP call to the Emerald API has a timeout, in seconds (default: 25):

```python
client = EmeraldHWS("your_email@example.com", "your_password", request_timeout_seconds=10)
```

## Error Handling
Every error raised deliberately by this package derives from `EmeraldError`:

```
EmeraldError
├── EmeraldConnectionError    the API or MQTT broker could not be reached
├── EmeraldTimeoutError       an operation ran out of time (also a builtin TimeoutError)
└── EmeraldApiError           the API answered, but not with what we asked for
    └── EmeraldAuthError      sign-in was rejected on the credentials
```

`EmeraldApiError` and `EmeraldAuthError` carry the evidence they were classified
from - `status_code`, `api_code`, `api_message` - so callers can log what actually
came back.

```python
from emerald_hws import EmeraldApiError, EmeraldAuthError

try:
    client.connect()
except EmeraldAuthError as err:
    # Catch this FIRST if you want to treat a rejection as terminal.
    print(f"Sign-in rejected ({err.auth_evidence}): HTTP {err.status_code}, code {err.api_code}")
except EmeraldApiError as err:
    print(f"Emerald is unhappy, retry later: {err}")
```

Note that `EmeraldAuthError` subclasses `EmeraldApiError`, so a plain
`except EmeraldApiError` catches credential rejections too and retries them. That
default is deliberate.

### Why a rejection may not mean a bad password
Emerald's API has returned authentication failures during its own outages, with
valid credentials. This library therefore never reports a credential rejection on
evidence that does not prove one:

- `EmeraldAuthError` is raised **only** by the sign-in endpoint. A 401 from any
  other endpoint means the *token* was refused, which is not the same thing, and
  is reported as `EmeraldApiError`.
- A 401/403 whose body is not JSON is an edge proxy or WAF talking, not the
  application, and is reported as `EmeraldApiError`.
- 429, 5xx and any unrecognised body `code` are reported as `EmeraldApiError`.
- `auth_evidence` records which signal fired: `"http_status"` for a 401/403
  response status, or `"body_code"` for an otherwise-ok response whose body `code`
  was 401/403. The HTTP status is the stronger signal - require it if you intend to
  make a rejection terminal.

### Finding out about a rejected password
The connection is mostly rebuilt in the background, where there is nobody to raise
`EmeraldAuthError` to. Pass `auth_error_callback` to be told when sign-in is rejected
during a rebuild, for example because the account password has changed:

```python
def on_auth_error(err):
    print(f"Emerald rejected the credentials: {err}")

client = EmeraldHWS("your_email@example.com", "your_password", auth_error_callback=on_auth_error)
```

It is only called for an HTTP 401/403, runs on its own thread, and may be called again
on each later rejection. `connect()` raises `EmeraldAuthError` directly instead.

## Callback for Updates
You can register a callback function to be notified when the state of any hot water system changes:

```python
def my_callback():
    print("Hot water system state updated!")

client = EmeraldHWS("your_email@example.com", "your_password", update_callback=my_callback)
```
