# BMTC GTFS feed attribution

Feed: [Vonter/bmtc-gtfs](https://github.com/Vonter/bmtc-gtfs), downloaded 2026-12-09. Feed version/start date: 2026-12-04; feed end date: 2027-12-04.

The repository publishes this database under the [Open Database License 1.0 (ODbL)](https://opendatacommons.org/licenses/odbl/1-0/). Preserve this attribution and license notice when redistributing the database or an adapted database. ODbL requires attribution for public use and, for public use or redistribution of an adapted database, sharing the adapted database under ODbL or a compatible license. Keep an unencumbered copy available if adding technical restrictions. See the full license for exact terms.

The feed's own `attributions.txt` identifies Bengaluru Metropolitan Transport Corporation as operator/authority and Vonter as producer. Suggested credit: “BMTC transit data compiled by Vonter from the Namma BMTC app; BMTC is the transit operator. Database licensed under ODbL 1.0.”

The GTFS publisher warns that the source app data can have incorrect timetables and stop timings, and that routes without functional live tracking are omitted. The ODbL notice is the publisher's license for this dataset; it is not a separate BMTC authorization for use of BMTC's app APIs or a guarantee that all underlying content rights are independently cleared.

## Reclaim City realtime feed and static crosswalk

The live connector consumes the public Bengaluru GTFS-Realtime JSON feeds published by [Reclaim City](https://maps.reclaim.city/bengaluru/rt/status.json). The crosswalk in `data/mappings/reclaim_city_ids.json` is derived from Reclaim City's static [Bengaluru GTFS archive](https://maps.reclaim.city/gtfs/bengaluru.zip), whose Phase 8 capture identified Vonter as publisher and ODbL as its license; its provenance also says the archive includes routes from the BMTC app added by Reclaim City. The feed archive and live telemetry are independent Reclaim City publications, not a direct BMTC-operated API. Keep the feed provenance, ODbL attribution/share-alike obligations, and Reclaim City source attribution with any redistributed adapted database. This attribution does not imply endorsement or establish BMTC permission for the independent live service.
