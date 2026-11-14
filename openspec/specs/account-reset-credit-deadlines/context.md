# Retired one-shot reset monitor

The user requested removal of the temporary monitor on 2026-11-13. Its script,
dedicated tests, logs/PIDs/locks and unsynced active change were removed. The
manual reset-credit API and account data were not changed. This is withdrawal
of the temporary automation, not a CLI-validated feature archive.

## Duplicate-reset prevention

Account-specific outcomes and credit identifiers belong in local operational
records, not versioned documentation. Retain any terminal records under
`var/quota-reset-once/` as evidence, not running automation. Do not discard
them to rearm an already completed operation.

For example, an acknowledged reset with verified full quota is a completed
operation; it must not consume another credit when a process restarts. An
expired monitor that never submitted a request is not evidence of a reset.

## Removal

The cleanup and monitor backup archives were permanently deleted at the user's
request on 2026-11-13. Removed files cannot be restored from those archives.
Only the terminal result records and this summary remain; no monitor is running.
