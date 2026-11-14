# runtime-portability Specification

## Purpose

See context docs for background.

## Requirements

### Requirement: Memory monitor startup remains portable across supported platforms

The resilience memory monitor MUST NOT prevent application startup on platforms where Unix-specific standard-library modules are unavailable. The system MUST resolve RSS measurement through a platform-appropriate provider when one exists, and MUST fall back to treating memory pressure telemetry as unavailable instead of crashing when no provider is available.

#### Scenario: Windows startup does not import Unix-only resource module

- **WHEN** the application starts on Windows
- **AND** the Python runtime does not provide the Unix-only `resource` module
- **THEN** the memory monitor imports successfully
- **AND** application startup continues without `ModuleNotFoundError`

#### Scenario: RSS provider unavailable does not crash request handling

- **WHEN** the memory monitor cannot resolve RSS from `psutil`, a platform API, or `resource`
- **THEN** RSS lookup returns an unavailable result without raising to callers
- **AND** memory warning and rejection checks do not crash request handling

### Requirement: Local launcher options preserve explicit operational boundaries

The Caddy launcher MUST default to loopback binding and MUST add a LAN bind only
when explicitly configured. Its stop-confirmation guard MUST succeed for non-stop
actions and MUST reject a primary stop without explicit confirmation. The Mihomo
launcher MUST JSON-encode selected route names, bound controller requests, and
fail when the controller rejects the selection instead of declaring the requested
route healthy. Health polling MUST be bounded.

#### Scenario: Start without a stop request
- **WHEN** a permitted start reaches the primary-stop guard
- **THEN** the guard succeeds under strict Bash error handling without stopping a service

#### Scenario: Select a named route
- **WHEN** a route name contains quotes, backslashes, or non-ASCII text
- **THEN** the controller receives that exact string as a single JSON name value
- **AND** a controller error causes launch failure

#### Scenario: Default gateway listener
- **WHEN** no bind override is configured
- **THEN** the gateway binds only to loopback
- **AND** explicit additional binding does not imply authenticated Linux-user identity
