# Change: Isolate Codex agent HTTP bridge transports

Codex session-risk routing correctly shares one policy and account-affinity domain across a
root session, but the HTTP bridge also reused one upstream WebSocket across sibling agent
threads. The upstream stream contains incremental events that are not always attributable by
response id, so concurrent root and subagent generations can be misrouted or dropped.

Keep policy classification and durable account stickiness at root-session scope while keying
the reusable HTTP bridge transport by concrete thread. This preserves the intended KYC/risk
contract without multiplexing streams whose events cannot be correlated soundly.

Within one concrete thread, overlapping turns must also avoid the same upstream transport.
OpenAI can emit a late terminal event without a usable response id after a downstream cancel,
timeout, or supersession. If a newer turn already shares that transport, the proxy must retire
the bridge to avoid cross-turn attribution. Allocate a busy-parallel bridge for the overlapping
turn instead, while preserving normal transport reuse for sequential turns.
