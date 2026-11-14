# Design

`CodexSessionIdentity.affinity_key` remains a tenant-scoped digest of the root session and
continues to drive sticky account selection. A new `transport_affinity_key` digests tenant,
root session, and concrete thread. Canonical HTTP bridge session keys use the transport key,
while their `_AffinityPolicy` retains the root affinity key and session-policy id.

Turns within one concrete thread therefore retain bridge continuity. Sibling root/worker/
reviewer threads share the same durable risk decision and account eligibility class but use
independent upstream transports, preventing anonymous incremental events from crossing
response owners.

The base concrete-thread bridge remains reusable only while it has no pending request,
discarded-request accounting, or submit lease. When a second turn overlaps an unresolved turn,
the existing hard-key busy-parallel mechanism allocates another transport rather than
multiplexing both responses. Root account affinity and previous-response ownership remain the
selection authority for the parallel bridge. Once the base bridge is idle, later sequential
turns continue to reuse it.

Durable owner resolution must preserve the original bridge key strength only for an established
canonical session-policy key. Legacy aliases derive strength from their durable canonical kind;
a turn-state alias must not upgrade a soft prompt-cache record or inject its response anchor.
In particular, a canonical concrete-thread Codex key remains hard after a durable
lookup; otherwise busy-parallel isolation would reject the overlapping turn as a soft key and
return a local 503 instead of allocating the isolated transport.

This is isolation, not replay. A request whose send may have reached upstream is never submitted
again automatically. A downstream detach can retire only its own bridge, while a successor that
was independently submitted on a parallel bridge remains unaffected by anonymous late events.
