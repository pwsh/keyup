# Importing a radio alias list

Someone else's list of radio IDs and names — a passive monitor's radio database, a
spreadsheet, an sdrtrunk playlist — can fill in the aliases of radios this archive has
heard. The import is always two steps: a **dry run** that changes nothing and produces a
report, and a **commit** of that reviewed dry run. A committed import can be **reverted**.

Everything here is admin-only (CLI on the server, **Admin → Radios → Import a radio list** in
the web UI, or `/api/admin/radios/import…` with an admin token or an admin's signed-in
session). Nothing in this flow is reachable by a guest,
and under the default guest settings an imported alias is never shown to a guest (see
[Provenance and guest visibility](#provenance-and-guest-visibility)).

```sh
# 1. dry run: prints a summary and the batch id, writes nothing but the batch record
keyup radios import list.csv \
    --system-map "METRO=Metro Net" --system-map STATE=skip \
    --origin "external monitor, neighbouring county" \
    --report dry-run.csv

# 2. review the summary and dry-run.csv, then commit exactly that batch
keyup radios import --apply 17

# 3. if it was wrong
keyup radios import-revert 17
```

## Formats

`--format auto` (the default) recognises the file from its content.

| Format | Shape |
| --- | --- |
| `sighting_csv` | A monitor's radio database with the header `Date,System,Site,Name,RadioID,Alias,Talkgroup,WACN,NETSYS,NAC,CNTRL,FREQ`. `WACN`, `NETSYS` and `NAC` are **hexadecimal** (`BEE01` is WACN 781825). `Date` is local time (the archive's `TZ`) as `YYYY/MM/DD HH:MM` or `M/D/YYYY[ H:MM]`; `1/1/1980` is the tool's "never heard" placeholder and rejects the row. `Site` and `Name` are both kept. `CNTRL` is the site's control channel in MHz; `FREQ` is ignored. This format cuts aliases at seven characters, so a seven-character alias from it is marked `head7` (possibly truncated). |
| `generic_csv` | A header row with at least `radio_id,alias`, and optionally `system,wacn,home_system,agency_code,unit_id,kind,last_heard,site,tgid`. Numbers are decimal; `0x` marks hex. `last_heard` takes the same date spellings or ISO 8601. |
| `sdrtrunk_xml` | sdrtrunk's `default.xml`: every APCO25 radio id of each alias, with the alias's `list` as the system name. Talkgroups in the file are ignored. |

A row is rejected (and counted by reason in the report) for a bad or out-of-range radio id,
bad hex or number, an unreadable or placeholder date, an empty alias, or an alias with the
characters a decoder leaves where it lost one (`?`, `~`, `*`).

## The system map

Every system name the list uses must be mapped, explicitly, to a keyup system — by name, or
by its numeric id — or to `skip`:

```
--system-map "METRO=Metro Net"   # rows naming METRO match radios of the keyup system "Metro Net"
--system-map STATE=skip           # rows naming STATE are counted and dropped
--system-map "*=Metro Net"       # rows naming no system at all
```

A name that is not in the map rejects its rows (`unmapped_system`; the report counts them per
name under `rows.unmapped_by_system`, which is how the web UI's "Read systems" step finds the
names to map): nothing is guessed. A
row is only ever matched inside the one system its name maps to, so the same radio number on
another system is never touched — a list from a neighbouring statewide system mapped to
`skip` cannot attach to this archive's radios by coincidence of numbering. A target that
names no system here fails the whole dry run.

Within the system the radio is matched against every row keyup holds for that radio id:
the exact `(WACN, home system)` form; else the single row whose home system is the list's
`NETSYS`; else the only row. Several rows with nothing to choose between them are all
proposed and the line is flagged `ambiguous`.

## Never creates radios

The import **never creates a radio**. A radio id this archive has not heard is reported as
`not heard by this archive` and skipped. There is no option to change that, in the CLI, the
API or the UI: the radios table is the list of radios that were actually heard here. The
legacy playlist import (`keyup playlist import`, `POST /api/radios/import`) keeps the same
rule: it counts unheard radio ids as `radios_not_heard` and skips them (docs/TALKGROUPS.md).

## The dry-run report

`keyup radios import FILE …` (or `POST /api/admin/radios/import`) plans the list and stores
one `radio_import_batches` row with status `dry_run`; no radio, candidate or sighting is
written. The CLI prints the summary and the batch id; `--report out.csv` writes the per-row
table, also at `GET /api/admin/radios/import/{id}/report.csv`. The JSON report
(`GET /api/admin/radios/import/{id}`) has these sections:

| Section | What it says |
| --- | --- |
| `origin` | The free-text note of where the list came from (`--origin`). |
| `rows` | Rows read, planned and rejected; `rejected_by_reason`; `skipped_by_system` (mapped to `skip`); cell `warnings` that did not reject the row (an unreadable talkgroup or control channel). |
| `match` | `matched`, `ambiguous`, `not_heard` (skipped, never created), and how many radios the list names. |
| `alias` | The alias rule's outcome per proposal (`by_outcome`): `applied`, `truncation_extension` (a seven-character alias completed by a longer one), `kept_manual` (an operator's alias, never replaced), `kept_longer`, `candidate_only` (a stronger source holds the alias), `no_change`, `kept`; and `by_reason`. |
| `shared_aliases` | Aliases carried by more than `suspect_shared_alias_min` ids (10; consoles, test lists), the suspect-alias report's test. |
| `numeric_only` | Aliases that are only digits. |
| `unknown_sites`, `unknown_talkgroups` | Sites and talkgroups the list names that keyup does not know, with counts. |
| `would_change` | Radio aliases changed, candidates and external sightings written; `radios_created` is always 0. |
| `control_channels` | The list's control-channel observations cross-checked against keyup and RadioReference (external corroboration only; nothing is stored from it). |
| `inference_preview` | What the alias prefix rules and the county-prefix convention would *suggest* (agency, kind, home system) for the matched radios once the list's aliases are applied. Suggestions only: after a commit they appear on the Radios page for an admin to accept or reject (docs/TALKGROUPS.md, "Suggested agency, kind and home system"). |
| `county_prefix_mismatch` | Only with `radio_id_county_prefix_enabled` on: rows whose alias starts with a county number (`52-E1`) other than the radio id's. A quarantine list to review; nothing is refused because of it. |

The per-row CSV has one line per list row and radio it names:
`line_no,system,radio_id,alias,confidence,status,reason,radio_pk,current_alias,current_source,outcome,outcome_reason,site,site_known,tgid,tgid_known,last_heard`.

## Commit

`keyup radios import --apply BATCH_ID`, or `POST /api/admin/radios/import/{id}/commit`,
applies a reviewed dry run:

1. **Only a dry run commits.** A committed or reverted batch answers `409`.
2. **The same list is not committed twice.** If another batch with the same file (SHA-256),
   the same system map and the same options is already committed, the commit is refused
   (`409`, `duplicate_of` names that batch). `--force` / `?force=true` commits it anyway —
   identical values are then `no_change`, but candidate and sighting counts go up again.
   Reverting the earlier batch first is usually what you want.
3. **What is applied is what was reviewed.** The list stored with the dry run is planned
   again against the archive as it is now. If that plan differs **materially** from the
   reviewed report, nothing is written and the commit is refused (`409`, with the
   differing report lines and both summaries under `drift`); run a new dry run and review
   that. *Materially* means any per-row report line whose `status` (matched, ambiguous,
   not heard, rejected, skipped), `radio_pk` or alias `outcome` is not what the reviewed
   report said — for example an operator named one of the radios in between (`applied` →
   `kept_manual`), or a radio that was not heard has since been heard (`not_heard` →
   `matched`). The alias a decision was taken against changing text without changing the
   outcome (one recorder name replaced by another), or a different list of unknown sites,
   is not material. `force` never overrides drift.
4. Each decision goes through the alias rule as source `import` with confidence `head7` or
   `unknown` and the list's date as its time. An operator's (`manual`) alias is never
   replaced, nor an on-air (`talker`) alias; every proposed value is kept as an alias
   **candidate** on the radio's page whatever the outcome; a radio whose alias changed
   records the batch in `radios.alias_batch_id`. The radios are applied a **chunk** at a
   time (see [Chunks, progress and resuming](#chunks-progress-and-resuming)), so ingest of
   a call from one of them waits at most for one chunk, never for the whole list.
5. Each proposed radio gets an **external sighting**: a `radio_sightings` row with source
   `import`, the site (by keyup site when the name matches one, else the list's text), the
   talkgroup, WACN and date the list reported. It is labelled "reported by an external list
   (not heard here)". The list's `NETSYS`, `NAC` and `CNTRL` are not stored anywhere: they
   are external corroboration, shown in the report's `control_channels` section only. An import never touches a radio's
   `last_seen_at`, `last_site_id`, `last_tgid` or `call_count`.
6. `radio_import_changes` records what changed: per radio whose alias changed, the old and
   new `alias`, `alias_source`, `alias_confidence`, `alias_updated_at` and
   `alias_batch_id`; and the batch's share (how many reports, first and last date) of each
   candidate and sighting row it fed. The batch becomes `committed`; one
   `radio.import_committed` activity row summarises it and each changed alias is a
   `radio.alias_changed` row. The P4 inference hook (agency / kind / home-system
   suggestions for the radios the list named) runs once, in that final step.

## Revert

`keyup radios import-revert BATCH_ID`, or `POST /api/admin/radios/import/{id}/revert`,
takes a committed batch back and marks it `reverted` (any other status answers `409`). A
commit that stopped part way can be reverted too: what it got done is taken back. Revert
runs a chunk of radios per transaction like commit:

- **Aliases** are restored to their value before the batch only where the radio still
  holds what the batch wrote (same alias, source and batch). An alias edited since — by an
  operator, an on-air promotion, or a later import — is kept, and counted as kept. If the
  value to restore was itself written by an import that has since been reverted, the value
  from before that import is restored instead.
- **Candidates and sightings** the batch wrote are removed. A row that another committed
  batch also reported (one rolling row per radio and value, or radio and site) keeps that
  batch's evidence: only this batch's share is subtracted, the row is re-claimed by the
  most recently committed other batch, and its dates and reported fields are rebuilt from
  what the remaining batches reported. Another batch's evidence is never deleted.
- The change records stay, as the audit trail; a reverted batch cannot be committed again
  (upload the list again for a new dry run).

## Chunks, progress and resuming

Commit and revert work through the radios a chunk at a time — 250 radios per transaction
(`CHUNK_RADIOS` in `app/ingest/radio_alias_commit.py`), in ascending radio row order.
Each chunk locks its radio rows `FOR NO KEY UPDATE`, in ascending radio number (the order
the call and event paths lock radios in, so the two cannot deadlock), writes that chunk's
aliases, candidates, sightings and change records, and commits. A call insert only takes
`FOR KEY SHARE` on its radio and does not wait at all; a call path that updates the radio
row waits for at most one chunk.

The drift check (step 3 above) runs once, up front, against the whole plan. While a
commit runs, the batch's `status` stays `dry_run` and `report.progress` (shown as
`progress` on the API's batch list and detail) says how far it got: `state` `committing`,
`radios_done` of `radios_total`, `chunks`. While a revert runs, `status` stays `committed`
with `state` `reverting`. When it finishes, `progress` is removed and `report.commit` /
`report.revert` records `chunks`, `max_chunk_seconds` (the longest a chunk held its radio
locks) and `resumed` (how many times it was continued).

If a commit or revert stops part way — the process is killed, the database restarts —
everything up to the last finished chunk stands. **Run the same command again** (`keyup
radios import --apply BATCH_ID`, `keyup radios import-revert BATCH_ID`, or the same API
call) and it continues after the last finished chunk; nothing is applied twice. A resumed
commit plans the list again and checks the radios it has not reached yet against the
reviewed report; the radios it already did are left out of that check (they now hold
what the batch wrote, and an edit made to one of them since is a later edit like any
other).

A commit can also stop with a `409` drift **part way**: a radio the commit had not reached
yet changed under it (an operator named it, an on-air alias arrived), so the reviewed
outcome no longer holds. The chunk that met it is rolled back, earlier chunks stand, and
the refusal says how many radios were committed (`drift.progress`). Committing again
re-checks the rest and refuses again while the change stands; revert the batch to take
back what was committed, then upload the list again for a fresh dry run. While a batch is
part way through a commit it counts as committed for the duplicate check; a batch part
way through a revert no longer does, and cannot be committed — finish the revert.

Measured on the shared test database (synthetic radios, one or two list rows each;
`KEYUP_IMPORT_TIMING=5000,7000 pytest -s tests/test_radio_alias_commit.py -k no_chunk_holds`):

| radios | mode | commit total | longest radio lock (commit) | revert total | longest radio lock (revert) |
|---:|---|---:|---:|---:|---:|
| 5,000 | 250 per chunk | 32.7 s | 1.6 s | 18.6 s | 0.9 s |
| 5,000 | one transaction (before) | 29.8 s | 29.8 s | 16.7 s | 16.4 s |
| 7,000 | 250 per chunk | 48.1 s | 1.6 s | 27.5 s | 0.9 s |
| 7,000 | one transaction (before) | 41.9 s | 41.9 s | 24.7 s | 24.5 s |

Chunking costs about 10–15 % in total time and caps the time any radio stays locked at
about a chunk's worth, whatever the size of the list. The longest single transaction of a
chunked commit (2.2 s at 7,000) is the final step, which runs the inference hook.

## Provenance and guest visibility

An imported alias carries `alias_source = import`, `alias_confidence` (`head7` or
`unknown`), `alias_updated_at` (the list's date) and `alias_batch_id`; the radio's page shows
the source and the other candidates, and the batch record keeps the `origin` note, the file
name and digest, the system map and who committed it.

Imported aliases are **never guest-visible** under `guest_radio_visibility=on_air_only`
(the default) or `hidden`. Under `on_air_only` a guest sees only on-air (`talker`) aliases —
or `manual` too, if `guest_alias_sources` says so — and `import` cannot be added to that
list; under `hidden` a guest sees no radio aliases at all. Only `public`, which opens the
whole radio directory to guests, shows a guest the stored alias whatever its source.
Provenance, candidates, sightings and import batches are staff-only under every setting. See docs/TALKGROUPS.md ("Radio aliases from a playlist")
for the alias rule and docs/OPERATIONS.md §8 for guest visibility.
