# Runtime and local launcher context

Local launchers are operator tools, not authentication mechanisms. Caddy defaults
to loopback; `CODEX_LB_CADDY_LAN_BIND_ADDR` adds a listener only when explicitly set.
For example, a LAN bind exposes the same routes to that network and therefore
requires suitable authentication/firewall controls. It cannot distinguish a local
Linux user from root. No running listener is changed merely by editing the file.

The Mihomo launcher probes ChatGPT and includes Taiwan exits alongside US exits
because tunnel reachability alone does not establish endpoint reachability.
`MIHOMO_OPENAI_SELECTION` selects the requested controller route, encoded as JSON.
A controller rejection is a launch failure, not success using whichever route
was previously selected. The final health check has eight bounded attempts.

Validate scripts without executing their startup bodies: extract only the guard
and selection functions with mocked curl, run Bash syntax checks, and use Caddy
adaptation to inspect listener configuration without opening a socket. Ordinary
backend changes must not invoke the gateway switch script.

## Operator overrides

Keep host-specific selections in the ignored local environment. For example,
set `MIHOMO_GOOGLE_GROUP_SELECTION` to a group from the local subscription
and `MIHOMO_GOOGLE_NODE_SELECTION` to a member of that group. With only the
group set, the current member is preserved. A controller rejection stops
the launcher. `MIHOMO_PROXY_SERVER_NAMESERVER` overrides proxy endpoint DNS
when a deployment requires a specific resolver. The optional Google watchdog
runs independently of the application backend.
