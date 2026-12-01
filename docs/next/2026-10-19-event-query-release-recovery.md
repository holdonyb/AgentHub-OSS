# Event query release recovery — 2026-10-19

The closed 1.1.0 / 4389fcb production canary failed before public reopening. The existing authenticated browser requested `/api/events`, whose authorization helper loaded all approximately 3.7 million Event IDs before applying the router's LIMIT. API RSS reached 2.315 GB and the shared host entered memory pressure. The prior nine real-database HTTP smoke checks omitted this route and the initial browser request group.

The approved rollback restored the formal frozen database, complete b1eb9f9 code, original Python runtime, original service/nginx configuration, and both online Workers. Original ingress reopened at **2026-10-18 16:27:36 UTC**. The existing Chrome login and 2468 active inbox sessions remained visible. Both online Workers had fresh heartbeats, no nonterminal Jobs or enabled schedules existed, and 25 restored Web/Worker artifacts matched the retained full archive. Raw database session count includes archived sessions and is therefore larger than the inbox count.

Security/deletion/policy ledgers were compared with the sealed pre-canary migrated copy and were unchanged. The failed database/WAL, failed code, and Windows failed bundle/runtime were preserved privately. No canonical Work writes, scheduler or external MCP enablement occurred. The temporary 40 GiB disk remains necessary for preservation and repair acceptance; it has not been released.

## Repair

- Event visibility is expressed through authorized source-resource predicates. Ordering, date windows and response limits remain in SQL; no historical Event ID list is materialized.
- Profiling then identified a second issue: Job authorization loaded 2690 complete historical results, using approximately 900 MB. It now reads only authorization fields in batches of 16 and reuses read decisions within the current listing. Subsequent requests recheck grants and session tombstones. Writes use the uncached authorization path.
- The SLO response excludes Job result bodies at load time, consistent with its existing summary response.
- Equal-time event ordering now includes the Event primary key as a deterministic tie breaker.
- The Linux isolated HTTP smoke now exercises actual initial browser routes, three repeated event/status polls, eight concurrent initial requests, and the candidate's closed-phase Runtime/Work API flags. Each current-version request has a 15-second budget and the process peak RSS budget is 512 MiB. These are explicit repair acceptance budgets, not historical measurements.

## Verified evidence so far

Focused resource authorization, event ordering/window/limit, revocation, tombstone, and Job metadata-query regression: **32 passed**. The new tests reject unbounded Event SELECTs and result-body loading during Job authorization, and verify that denied recent events do not displace older authorized events.

Same-host, read-only, isolated profiling on the formal migrated database:

| Query | Returned | Seconds | Process peak RSS |
| --- | ---: | ---: | ---: |
| Events | 200 | 1.451 | 197 MiB |
| Events repeated | 200 | 1.297 | 207 MiB |
| Seven-day SLO | 5000 | 2.799 | 219 MiB |

The separate real HTTP smoke on a disposable copy passed **35 checks**. Existing owner/session visibility passed; first events request 10.829 seconds, later polls 1.281–1.360 seconds; status polls 1.925–2.055 seconds; slowest concurrent initial request 6.503 seconds. Process peak RSS **427804 KiB / 418 MiB**, below the 512 MiB budget. Private network, empty capabilities and inaccessible production paths were verified, and the isolated server stopped cleanly. The original migrated source hash remained unchanged.

Server evidence: `/opt/agenthub-rehearsal-20261018/event-repair-20261019/output/readonly-profile-v4.json` and `/opt/agenthub-rehearsal-20261018/storage/event-repair-http-20261019/run/result.json`. The latter's `source-inputs.json` identifies exact source bytes. These are repair-validation results, not a newly sealed/approved release. Full API regression is still running. Existing 4389 source archives and evidence tools remain immutable.

Next: finish full regression, seal a new candidate, bind release/migration/browser/mixed-client evidence to it, and prepare the concrete new production change. Preserve runtime import paths and invoke the Linux update shell explicitly; both were additional deployment configuration defects corrected during the failed canary. Worker version labels can retain old registration metadata even after a bundle update; acceptance must use installed-file hashes and capabilities. Signed native/mobile cold-start and physical voice/Recorder acceptance remain separate unresolved scope from the earlier handoff.
