# BMTC interchange mapping policy

Journey planning currently transfers only when the arriving and departing GTFS trips share the same `stop_id`. This is the safe behavior for the imported data.

Repeated names and close coordinates are candidate discovery clues only. They do not establish that a passenger can walk between platforms, that a path is open, or that a transfer is feasible. In the current database, hub areas contain multiple IDs and platform records (for example Central Silk Board and Kempegowda Bus Station); no pedestrian links were verified in this audit. No IDs are merged and no walking time is inferred.

A future interchange registry must be separate from GTFS source records and auditable. Each directed link should include:

- `from_stop_id`, `to_stop_id` (retain both original IDs)
- `walk_seconds` (only when sourced from a verified accessible pedestrian connection)
- `evidence_source` and a short evidence description
- `verified_at`, `verified_by`, and `status` (`candidate` or `verified`)
- accessibility constraints or uncertainty where known

Only `verified` links with evidence may participate in transfer planning. Walking time must be reported separately from bus travel time and included in connection-feasibility checks. Candidate links must never be used as a fallback. Until such evidence is available, exact-stop matching remains in force.
