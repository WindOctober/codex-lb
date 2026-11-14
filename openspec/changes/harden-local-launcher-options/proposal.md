# Harden local launcher options

## Why

The pending gateway and egress launcher changes need bounded, explicit behavior.
A no-op stop guard must not abort start under `set -e`, and configurable route
names must be encoded as JSON rather than interpolated into controller requests.

## What changes

- Preserve loopback-only gateway defaults; allow an explicitly configured additional bind address.
- Make non-stop guard checks succeed without weakening explicit primary-stop confirmation.
- Probe the ChatGPT endpoint with bounded retries and include Taiwan exits in the OpenAI pool.
- Encode selected route names safely and fail clearly if the controller rejects selection.

## Scope

Offline script/configuration validation only. Do not restart Caddy, Mihomo, or the
primary backend. Listener binding does not identify Linux users or implement authentication.
