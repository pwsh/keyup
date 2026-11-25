# Talkgroup fields

A talkgroup row is mostly numbers the recorder discovered on its own — the tgid, the system,
the call count. Three of its fields are not: **agency**, **category** and **service tag** are
classifications a person makes, and they are what turn a list of channel numbers into
something you can filter, colour and reason about.

This page says where each of the three comes from, what to put in it, and what setting it
actually changes. The same words appear on the **Help** page in the app (`/help`, the
"Talkgroup fields" section), because both render `backend/app/vocabulary.py` rather than
keeping their own copy — the API serves it at `GET /api/directory/vocabulary` and
`backend/tests/test_vocabulary.py` fails if the tables below drift from the code.

The three fields are edited together in the talkgroup dialog on the **Talkgroups** page, on
a batch of channels at once in the bulk-edit drawer, and in bulk from a playlist CSV
(`keyup playlist import`) or a RadioReference sync.

---

## Agencies

### Where they come from

The `agencies` table is usually seeded from an agency list — typically your county dispatch
centre's own, exported from its CAD/incident system. The seed CSV holds four columns (`code`,
`name`, `short_name`, `kind`; see `examples/agencies.example.csv`), and `keyup seed-agencies`
loads it. **Nothing is seeded unless you name the file**, so a fresh install starts with an
empty agency list.

Keep your own files in a directory of your choosing — the *site directory* — and name it in
`.env`. compose mounts it read-only at `/site` in the `migrate` container (with
`KEYUP_SITE_DIR` blank it mounts the repository's `examples/` instead, which only shows the
format):

```bash
# .env
KEYUP_SITE_DIR=/path/to/my/site                    # mounted at /site in the migrate container
KEYUP_SEED_AGENCIES=/site/agencies.csv             # migrate runs `seed-agencies --if-configured`
```

With both set, every `docker compose up` seeds (or re-seeds, below) after the migrations.
To run it once by hand instead, from the same mount:

```bash
docker compose run --rm migrate keyup seed-agencies --csv /site/agencies.csv
# try the fictional example list:  --csv /site/agencies.example.csv  (KEYUP_SITE_DIR blank)
```

The codes are the CAD system's own (an ORI such as `XX0000100`, a department code
such as `EXAMPLEPD`, the dispatch centre's own code), which is the entire point: a call
correlated against a CAD incident matches on the code, so it has to be the same string on
both sides.

Not everything this receiver hears belongs to one of the seeded agencies. A neighbouring
county's sheriff, a railroad, a school district, a federal task force, a hospital's own
security — the CAD system has no code for any of them. Those are added in Keyup, on **Admin → Agencies**,
and are marked `source: local`.

<!-- generated:agency-sources -->
| `source` | Meaning |
| --- | --- |
| `seed` | Loaded from the agency list this deployment seeds from (keyup seed-agencies). Keep the codes the same as an outside system's — a CAD system's agency codes, say — and a record there matches on them. Re-seeding refreshes the name unless somebody here has edited it. |
| `local` | Added in Keyup for an agency the seeded list has no code for — a neighbouring county, a railroad, a school district, a federal unit. It is yours to rename, deactivate and delete, and a re-seed never touches it. |
<!-- /generated:agency-sources -->

### How a re-seed behaves

`keyup seed-agencies` is safe to run at any time. Three rules, implemented in
`backend/app/seed/__init__.py` and covered by `backend/tests/api/test_agencies.py`:

1. **A row the CSV does not name is never touched and never deleted.** That is every `local`
   agency. The seed does no `DELETE` at all — a talkgroup or a radio may be pointing at the
   row, and deleting it would leave a code the API then refuses to save.
2. **A `local` row whose code collides with a CSV code keeps its own values.** If the CAD
   system later issues a code somebody here already used, that wants a person looking at both rows,
   not a silent overwrite. `--force` does *not* override this rule.
3. **A seeded row somebody has renamed here keeps the new name.** Editing an agency through
   the admin API stamps `edited_at`, and the seed skips the name, short name and kind of any
   stamped row. `keyup seed-agencies --force` is the explicit "the seeded list wins" button,
   which is also how an upstream rename lands; it clears the stamp so the row goes back under
   ordinary refresh.

A row nobody has edited is refreshed exactly as it always was, so a fresh database and an
untouched deployment behave as before.

### Adding, retiring and deleting

**Admin → Agencies** lists every agency with its source, whether it is active, and how many
talkgroups and radios point at it. (`?tab=directory` still lands there — the tab was called
"Directory" before agencies got one of their own.) Name, kind and active are edited in the
row itself and save on blur; the pencil opens the fuller form, which is where the short name
lives and where a seeded row's name is overridden.

- **Add** takes a code, a name and a kind. The code is validated against `^[A-Z0-9_-]{2,16}$`
  and must be unique. It is the primary key everything else points at, so it cannot be
  changed afterwards — a wrong one is deleted and retyped while nothing references it yet.
  Pick something that reads as the agency (`NORTH_SO`, `SHORTLINE_RR`) unless the agency has a real
  ORI or CFS code, in which case use that.
- **Edit** changes the name, short name, kind and active flag, on seeded rows as well as
  local ones. A seeded name is often the one CAD shouts in all caps; this is how it is made
  readable. A `local` row's name is editable in the table; a seeded row's is not, because
  `keyup seed-agencies` owns that spelling until an edit stamps `edited_at` — so overriding
  it goes through the pencil, where that consequence is stated.
- **Deactivate** (`active: false`) is the retirement that is not a delete. The agency drops
  out of the pickers, and every call, talkgroup and radio still mapped to it stays exactly as
  it is, so the history keeps reading correctly. This is the right answer for a department
  that merged or disbanded.
- **New agency** on that tab, and a **"New agency…"** entry at the foot of the agency picker
  on the Talkgroups page, open the same add form — an admin who finds a channel belonging to
  an agency Keyup does not know yet can create it without leaving the row being mapped.
- **Delete** is refused (409) for a seeded row — it is the CAD system's to issue and the next seed
  would put it back — and refused for any row something still points at, with the four counts
  in the response so the page can say what to reassign.

### What mapping a talkgroup to an agency does

- **Filters.** `GET /calls?agency=EXAMPLEPD` and the agency filter on the Calls page resolve
  through this map: an agency matches the calls on the talkgroups mapped to it. An agency
  with no talkgroups mapped simply matches nothing.
- **Correlation with CAD.** An agency's talkgroups answer "which channels would a call for
  this police department at 14:32 have been on?", which is what lets an external CAD
  integration line an incident up against the audio.
- **Roster.** Radios, units and personnel carry an `agency_code` too, and a unit callsign is
  unique *per agency* — `E1` means a different engine to each one.
- **Statistics.** Volume on the Stats page can be broken down by agency.

The county's shared dispatch and interop channels can be mapped to the dispatch centre's own
agency row rather than left blank: unlike a NULL, it is a value `?agency=` can actually ask for.
Channels flagged `shared` are additionally reported on *every* agency's
`shared_talkgroup_ids`, so a consumer can discover that set rather than hardcode it.
`keyup mark-shared` flags them — tgids as arguments or one per line in `--file` — and fills a
blank `agency_code` with `--agency CODE`, or with the `shared_agency_code` setting
(`SHARED_AGENCY_CODE`, Admin → Settings → Directory) when `--agency` is not given:

```bash
docker compose run --rm migrate keyup mark-shared --system "Example System" \
  --file /site/shared-talkgroups.txt
```

### Classifying many talkgroups from a rules file

`keyup classify-talkgroups --rules FILE` replays an ordered list of
`alias regex → {category, service_tag, agency_code}` rules over the directory
(`examples/classification.example.csv` is the format, with comments; put your copy in the site
directory and pass it as `/site/…` through `docker compose run --rm migrate keyup …`, as
above). The first matching rule
wins, a talkgroup no rule matches is left alone, and it only fills blanks unless `--overwrite`
is given. Without `--apply` it prints the plan and writes nothing; `--radios` adds a pass that
gives each radio the agency of the talkgroups it is most heard on.

### Agency kinds

Six words, kept small so a CAD system's agency list maps onto them without a translation table. The list is closed.

<!-- generated:agency-kinds -->
| Kind | What it names |
| --- | --- |
| `dispatch` | The dispatch centre itself. Usually the one row of this kind, and it is what the shared and interop channels are mapped to when no single department owns them. |
| `police` | A municipal police department. |
| `sheriff` | A county sheriff's office, including its jail and civil divisions. |
| `university` | A university's own department — campus police, campus fire, campus EMS. |
| `fire` | A fire department or fire district, volunteer or career. |
| `ems` | An ambulance service, whether county-run, hospital-based or private. |
<!-- /generated:agency-kinds -->

---

## Finding a channel: filtering and sorting the list

The **Talkgroups** page is the whole directory, and on a real deployment that is more rows
than a screen. Every column it shows can be both sorted and filtered, and both are done by
the **server**: a page caps at 500 rows, so a table that sorted or narrowed what it had
been handed would be answering "of the channels on this screen, which are not transcribed"
under a header that reads "not transcribed".

* **Sorting.** Click any header. A second click on the same one turns it around; the first
  click on a new one starts at the interesting end (the busiest, the most recent, the ones
  that are on). Channels with nothing in the column sort last either way, and a favourited
  channel still floats to the top of the page it is on.
* **The filter row** sits under the headers. Category, service tag and agency are pickers
  over the same vocabularies the edit dialog uses; **Record**, **Transcribe**, **Shared**
  and the three export flags are three-valued — *any*, *on*, *off* — because the audit an
  operator actually runs is "what is **not** going to OpenMHz", which a checkbox cannot
  ask. The system picker and the search box are in the toolbar, and "Show hidden" still
  decides whether hidden channels are in the answer at all.
* **Filters are the URL.** Everything in force is in the query string under the API's own
  parameter names (`?category=fire&export_openmhz=false&sort=-calls_24h`), so a filtered
  view is a link you can paste to someone else and a view that survives a reload and the
  back button.
* **Chips above the table** list every filter in force with an ✕ on each, and a **Clear
  all** that leaves the sort alone. A filter that arrived in a link is offered back as a
  chip even when its column is not on screen — a guest cannot see the Transcribe column,
  but can still take a Transcribe filter off.
* **A guest gets the same filters and sorts** for the columns they can see. The columns
  that exist only to change something — the tick boxes, the swatch, the policy switches —
  are not shown to them at all, so neither are their filters.
* Counts follow the filter: the "Showing 1–40 of 40" line under a filtered table describes
  the filtered directory, not the whole one.

The same question can be asked of the API directly — `GET /api/talkgroups` takes every one
of these as a query parameter, documented in the OpenAPI schema at `/api/docs`.

---

## Categories

`category` is **this archive's own** coarse bucket for what kind of channel something is. It
is not RadioReference's vocabulary and it is not the recorder's — it is the twenty values the
UI knows how to draw, filter and count.

A category colours the channel's icon on Calls and Live, gives the Calls filter rail and its
facet counts something to group by, is the `category` an alert rule matches and a webhook
payload carries, and is one of the columns the statistics page breaks volume down by. It does
**not** affect recording, transcription or retention — those are the channel's own settings.

There are eight colour slots and twenty categories, so related kinds share a colour
(corrections and security sit with law; rail and aviation with transit) and the icon's glyph
says which member of the family it is.

A channel with no category set is drawn and counted as `other`. A large `other` count on the
Talkgroups page is a to-do list, not a category.

<!-- generated:categories -->
| Category | Name | What belongs in it | RadioReference tags that land here |
| --- | --- | --- | --- |
| `law` | Law enforcement | Police, sheriff and campus-police traffic — dispatch, car-to-car and tactical channels alike. The busiest bucket in this archive and the one the Calls filter is reached for most. | `Law Dispatch`, `Law Tac`, `Law Talk` |
| `fire` | Fire | Fire-department channels: the dispatch channel an alarm goes out on and the fireground and talk channels the crews work on afterwards. | `Fire Dispatch`, `Fire-Tac`, `Fire-Talk` |
| `ems` | EMS | Ambulance and paramedic traffic, and the hospital channels the crews reach the receiving end on — it is the same incident from the other side of the radio. | `EMS Dispatch`, `EMS-Tac`, `EMS-Talk`, `Hospital` |
| `multi` | Multi-service | Channels several services share as a matter of course: a combined dispatch channel, a joint tac channel, an EOC channel that is by definition everybody at once. Not the same as interop, which is for the channels set aside for it. | `Emergency Ops`, `Multi-Dispatch`, `Multi-Tac`, `Multi-Talk` |
| `interop` | Interoperability | The mutual-aid and interoperability channels that exist so agencies who do not normally share a system can talk on a bad day — the national and statewide calling channels and the county's own shared talkgroups. | `Interop` |
| `pw` | Public works | Public works: streets, sanitation, parks, snow and the county's own maintenance crews. Quiet most of the year and the busiest channel on the system in a storm. | `Public Works` |
| `utility` | Utilities | Water, sewer, gas and electric utilities — the crews who turn up when a line is down. Often a separate system this archive only hears the conventional half of. | `Utilities` |
| `transit` | Transit | Buses and the paratransit fleets, plus the road-and-highway operations traffic that is not public works. Rail and aviation get their own buckets. | `Transportation` |
| `rail` | Rail | Railroad road, yard and dispatcher channels, including the freight lines that cross the county. | `Railroad` |
| `aviation` | Aviation | Airport ground, tower and air-ambulance traffic, and the aircraft channels the county's own air support uses. | `Aircraft` |
| `schools` | Schools | School districts and universities: buses, buildings-and-grounds, athletics and the district's own security where it is not sworn law enforcement. | `Schools` |
| `corrections` | Corrections | Jail and prison operations, transport and court security. Coloured with law because it is the same family of traffic, and kept separate because the volume and the retention question are not the same. | `Corrections` |
| `security` | Security | Private and institutional security that is not a sworn agency — hospital security, mall and campus patrols, event staff. | `Security` |
| `federal` | Federal | Federal civilian agencies: the marshals, the alphabet agencies, the VA and the federal side of a joint operation. | `Federal` |
| `military` | Military | Military channels, including the National Guard units that appear on a state system during a deployment or a disaster. | `Military` |
| `media` | Media | Broadcast and press channels — news crews, remote trucks and the outlets' own dispatch. | `Media` |
| `business` | Business | Ordinary commercial licensees: taxi and tow companies, contractors, delivery fleets, the businesses that share a repeater. | `Business` |
| `ham` | Amateur radio | Amateur-radio channels, repeaters and the ARES/RACES nets that stand up during an event. | `Ham` |
| `data` | Data | Channels that carry data rather than voice — telemetry, paging, MDT and control traffic. Almost always worth turning transcription off on. | `Data` |
| `other` | Other | The bucket for a channel that belongs in none of the above, and where a channel nobody has classified ends up. A large `other` count on the Talkgroups page is a to-do list, not a category. | `Deprecated`, `Other` |
<!-- /generated:categories -->

---

## Service tags

`service_tag` is **RadioReference's** vocabulary, stored verbatim in RR's own spelling —
`Fire Dispatch`, `Law Tac`, `Public Works` — rather than slugged. It is somebody else's
classification, and keeping RR's own words means a re-sync, an export or a support question
can be matched back to the RR database page without a translation table. A tag is written by
the RadioReference sync, by a playlist CSV import, or by hand in the talkgroup dialog; input
is matched case-insensitively, so `fire-tac` lands on `Fire-Tac`.

RR splits a service by **role** — dispatch, tac, talk — which is a distinction worth keeping
(`Fire-Tac` is a different channel from `Fire Dispatch`) but not one worth colouring
differently. So the service tag is the fine classification and `category` is the coarse one
the UI uses, and every tag maps to exactly one category:

- all three fire roles collapse to `fire`, all three law roles to `law`, all three EMS roles
  to `ems`;
- `Hospital` joins `ems`, because it is the same traffic from the receiving end;
- `Emergency Ops` joins `multi`, because an EOC channel is several services at once by
  definition;
- `Deprecated` is RR's "this used to be something", and there is nothing to say about it
  beyond `other`.

Setting a service tag on a channel that has no category yet fills the category in from this
mapping; it never overwrites a category somebody has already chosen.

<!-- generated:service-tags -->
| RadioReference tag | What RR means by it | Category it maps to |
| --- | --- | --- |
| `Aircraft` | Air-to-ground and airborne traffic — air ambulance, law-enforcement aircraft, airport operations. | `aviation` |
| `Business` | A commercial licensee's own channel: taxis, tow trucks, contractors, delivery fleets. | `business` |
| `Corrections` | Jail, prison, inmate transport and court security. | `corrections` |
| `Data` | A channel carrying data rather than voice: telemetry, paging, MDT or control traffic. | `data` |
| `Deprecated` | RR's marker for a channel that used to be something and no longer is; kept so a re-sync does not quietly resurrect it. | `other` |
| `Emergency Ops` | Emergency-management and EOC channels — the ones that come alive during a declared incident. | `multi` |
| `EMS Dispatch` | The channel an ambulance is dispatched on. | `ems` |
| `EMS-Tac` | The tactical channel an EMS crew moves to once it is working an incident. | `ems` |
| `EMS-Talk` | EMS administrative and general talk traffic that is neither dispatch nor tactical. | `ems` |
| `Federal` | A federal civilian agency's channel. | `federal` |
| `Fire Dispatch` | The channel a fire alarm goes out on. | `fire` |
| `Fire-Tac` | A fireground or tactical channel the crews work an incident on. | `fire` |
| `Fire-Talk` | Fire administrative and general talk traffic away from an incident. | `fire` |
| `Ham` | Amateur radio: repeaters, nets and the ARES/RACES traffic that stands up in an emergency. | `ham` |
| `Hospital` | Hospital channels, including the med-control traffic between a crew and the receiving facility. | `ems` |
| `Interop` | A mutual-aid or interoperability channel set aside for agencies who do not share a system. | `interop` |
| `Law Dispatch` | The channel a police or sheriff unit is dispatched on. | `law` |
| `Law Tac` | A law-enforcement tactical channel: a pursuit, a perimeter, a warrant service. | `law` |
| `Law Talk` | Law-enforcement car-to-car and administrative traffic that is not dispatch or tactical. | `law` |
| `Media` | Broadcast and press: news crews, remote trucks and the outlets' own dispatch. | `media` |
| `Military` | Military channels, including National Guard units operating on a state system. | `military` |
| `Multi-Dispatch` | One dispatch channel serving more than one service — a combined law/fire/EMS dispatch. | `multi` |
| `Multi-Tac` | A tactical channel more than one service works an incident on together. | `multi` |
| `Multi-Talk` | General talk traffic shared by more than one service. | `multi` |
| `Other` | RR's catch-all for a channel none of its other tags fits. | `other` |
| `Public Works` | Streets, sanitation, parks, snow removal and municipal maintenance crews. | `pw` |
| `Railroad` | Railroad road, yard and dispatcher channels. | `rail` |
| `Schools` | School districts and universities: buses, buildings and grounds, athletics. | `schools` |
| `Security` | Private or institutional security that is not a sworn agency. | `security` |
| `Transportation` | Buses, paratransit and road-and-highway operations. | `transit` |
| `Utilities` | Water, sewer, gas and electric utilities and their field crews. | `utility` |
<!-- /generated:service-tags -->

---

## Record and transcribe

Two switches, one decision in two halves: **Record** keeps the channel's *audio*, **Transcribe**
keeps its *words*. Both default on, both are edited in place on the Talkgroups page and in the
bulk-edit drawer, and neither is visible to a guest.

| Record | Transcribe | An export service selects the channel | What happens |
| --- | --- | --- | --- |
| on | either | either | Today's behaviour: the recording is kept for its retention window. |
| off | on | either | Ingested, transcribed and exported as usual, then the audio file is deleted. The call, its metadata and its transcript stay. |
| off | off | yes | Ingested and exported, then the audio file is deleted. Never transcribed. |
| off | off | no | The recorder is told to stop uploading the channel at all (`skip_talkgroups` in its desired state). A recorder on an older build that uploads it anyway has the metadata stored and the audio deleted on the next pass. |

On a **conventional** (not trunked) system the last row is carried out by Keyup itself: the
recorder's `skip_talkgroups` list is keyed by tgid alone, and a conventional channel's tgid is
a number the recorder assigns inside one system, so the same number is a different channel on
the next. Instead the upload is answered `Call imported successfully.`, so the recorder does
not spool and retry it, and nothing is stored: no call, no recording, no transcription job.
The activity log records it as `call.not_recorded`. A channel Keyup has never seen is always
stored, because a new talkgroup starts with Record on.

"An export service selects the channel" means Broadcastify Feed, Broadcastify Calls or OpenMHz
would publish it under its current `talkgroup_mode` — and in `all` mode, the shipped mode, every
channel is selected, so nothing is ever skipped at the recorder until an operator narrows a
selection. See [EXPORTERS.md](EXPORTERS.md).

Turning Record off is never retroactive and never retroactively undone: `calls.audio_policy` is
written at ingest and never re-derived, so the calls already in the archive keep whatever they
were recorded under. The deletion itself is a worker pass every 60 s, which waits for the
transcript to finish, for any queued upload to leave the ledger, and for a two-minute grace
after ingest so export discovery has had its say. A discarded call reads `audio_state:
"discarded"` — beside `purged`, which is retention expiring a recording that *was* kept — and
plays nothing, exactly as an encrypted call does.

---

## Radio aliases from a playlist

(A radio alias list from somewhere else, such as an outside monitor's radio database, is a
different path: it is dry-run, reviewed, committed and revertible. See docs/RADIO_IMPORT.md.)

A playlist (`keyup playlist import`, `POST /api/talkgroups/import`, `POST /api/radios/import`)
also names radios: sdrtrunk's `<id xsi:type="radio">` entries. Talkgroup aliases are
overwritten as described above; a **radio's** alias is not simply overwritten any more. Every
radio alias records where it came from (`alias_source`), and one rule
(`backend/app/services/alias.py`) decides which source wins:

| Rank | Source | Meaning |
| --- | --- | --- |
| 3 | `manual` | Typed in on the Radios page or the radio's page, or a candidate accepted with **Use this**. |
| 2 | `talker` | The radio's own on-air talker alias. |
| 1 | `import`, `playlist` | A radio list, or a recorder playlist imported here. |
| 0 | `recorder` | The name a recorder sent with a call (ingest only fills an empty alias). Aliases stored before provenance existed count as this. |

- An alias set by hand is **never** replaced by a playlist (or by any other automated source).
  The import result counts these as `kept_manual` (CLI: `radios_kept_manual`).
- A higher rank replaces a lower one; a lower rank never does.
- Between `import` and `playlist` the newer one wins, unless one value is a longer form of the
  other, in which case the longer one is kept.
- A seven-character alias that may have been cut short (a list format known to truncate) is
  replaced by a longer value that starts with it, whatever the source — except over `manual`.
- A playlist entry with an empty name no longer clears a radio's alias.
- A playlist **never creates a radio**. A radio id this archive has never heard on the system
  is reported and skipped: the import result counts the distinct ids as `radios_not_heard`
  (CLI and API alike), and `created` counts talkgroups only. This is the same rule the radio
  list import keeps (docs/RADIO_IMPORT.md, "Never creates radios"): the radios table is the
  list of radios actually heard here. A talkgroup the playlist names is still created when it
  has never been heard, so the directory is filled in ahead of the traffic.

Nothing a source proposes is lost: every value is kept as a **candidate** on the radio's page
(the Alias card, `GET /api/radios/{id}/aliases`), where an operator can make one the radio's alias
with **Use this** (`POST /api/radios/{id}/aliases/accept`). Clearing the alias by hand clears its
source too, so the automated sources may fill it again. Each change is logged in the activity
feed as `radio.alias_changed`.

Alias provenance and candidates are for signed-in readers only. Under
`guest_radio_visibility=on_air_only` (the default) and `hidden`, a guest is never shown an alias
that came from an import, a playlist or a recorder; under `on_air_only` the setting
`guest_alias_sources` (default `talker`; `talker,manual` adds hand-set aliases) decides which
stored aliases a guest may see. `public` shows guests the directory as signed-in readers see it,
provenance excepted (docs/OPERATIONS.md §8).

## On-air aliases become radio aliases

trunkd decodes the talker alias each radio sends with a transmission, and keyup stores it on the
call. The worker turns those into radio aliases (`backend/app/services/alias_promotion.py`):

- Every 15 minutes it adds the talker aliases of the calls ingested since its last pass to each
  radio's alias candidates (`source=talker`, with a sighting count and the first and last time
  heard). A transmission reconciled as a duplicate of another counts once.
- For each radio it touched, it looks at the talker values heard in the last
  `alias_promote_window_days` (90). The most-heard value becomes the radio's alias when it was
  heard at least `alias_promote_min_sightings` times (3) **and** is at least
  `alias_promote_min_share` (0.8) of what the radio sent. A radio that keys up under several
  names (a console, a shared position) reaches neither, keeps its alias, and its page shows the
  competing values.
- The promotion goes through the same rule as every other source (rank 2 above): a hand-set
  alias is never replaced, an imported or recorder alias is, a seven-character import is
  extended by the full name, and a talker value that is only a shorter start of the radio's
  current talker alias stays a candidate. When the radio is reprogrammed and the consensus
  moves to a new name, the alias follows.
- "Heard in the last 90 days" is decided per value, not per call: each candidate keeps one
  lifetime sighting count, and a value takes part in the vote with **all** of its sightings
  as long as it was last heard inside the window. So after a radio is reprogrammed, the old
  name can outvote the new one (or hold the new one below the share) until the old name's last
  sighting falls out of the window, which can take up to `alias_promote_window_days`. A
  shorter window makes a rename take effect sooner; accepting the new value on the radio's
  page (it becomes a hand-set alias) takes effect at once.
- Values that are only digits (`466`), or that carry `?`, `~` or `*` (characters the decoder
  could not read), are kept as candidates but never promoted.
- A winning value is also held back (verdict `cut_off` or `shared` in the summary) when it
  names a position or a cut-off prefix rather than one unit:
  - **cut off**: it ends in `_`, `-`, `.`, `/` or a space (`82_SCSO_`), or it is eight
    characters that begin a longer value some radio sends (`92_Conso` against `92_Console1`);
  - **shared**: another radio already has it as its alias, or another radio sends it at least
    `alias_promote_min_sightings` times in the window. One unit stored in several address
    forms (plain and fully qualified `WACN.SYS.ID`) counts as one radio, not several.

All four knobs are in **Admin → Settings → Directory** ("On-air aliases"); turning
`alias_promote_enabled` off stops the pass, and it catches up from where it stopped when it is
turned on again (at most a day of calls per pass).

The worker counts only what is ingested after its first pass. History is a one-off backfill:

```sh
keyup radios promote-aliases --since 2025-09-01 [--until 2026-11-01] [--step-days 7] [--dry-run]
```

It reads `calls` a window at a time by start time (read-only on `calls`), commits each window,
promotes at the end, and prints a summary: calls read, candidate pairs (and how many are not
names), radios touched, the consensus verdicts and what each promotion did. It counts only the
calls the worker has not (everything ingested up to the worker's watermark, which it sets first
when the worker has not run yet), and it remembers each range it walked: a second run over an
overlapping range is refused, because sightings would be counted twice (`--force` overrides).
`--dry-run` writes nothing. Without `--since` it walks the consensus window.

## Suspect aliases

**Admin → Radios** lists, per rule, how many radios have an alias worth a second look; each
count opens the Radios page filtered to those radios (`/radios?flag=<rule>`), where they are
fixed the usual way. The report is computed on demand over the whole directory and changes
nothing (`backend/app/services/suspect_aliases.py`).

| Rule | Flags a radio when |
| --- | --- |
| `head7` | its alias may be cut at seven characters: the confidence says `head7`, or it is seven characters long, not an on-air value, and another radio in the same system has a longer alias that starts with it |
| `corrupt_chars` | the alias carries `?`, `~` or `*` (a character the decoder could not read) |
| `numeric_only` | the alias is only digits and separators (`466`, `57-213`) |
| `equals_radio_id` | the alias is the radio's own id |
| `shared_alias` | more than `suspect_shared_alias_min` (10) different radio ids in the system carry the same alias: a console or position name, or a fleet default |
| `county_prefix_mismatch` | only with the county-prefix convention on (`radio_id_county_prefix_enabled`): the alias starts with a two-digit county number (`52-E1`) other than the one the seven-digit radio id starts with |
| `test_keyword` | the alias contains one of `suspect_test_keywords` (`TEST`; comma-separated, case-insensitive; blank turns the rule off) |
| `conflicting_talker` | the radio's on-air aliases in the consensus window disagree: the top value is below `alias_promote_min_share`, or two values tie with at least `alias_promote_min_sightings` each. Such a radio usually has no alias, because promotion stopped |

The two `suspect_*` thresholds are in **Admin → Settings → Directory** ("Suspect aliases"). The
same report is `GET /api/admin/radios/suspect-aliases?rule=&system=&page=` (admin only; JSON
with per-rule counts and a page of radios) and `…/suspect-aliases.csv` (every flagged radio), and
on the command line:

```sh
keyup radios suspect-aliases [--rule shared_alias] [--system "Example System"] [--csv]
```

## Suggested agency, kind and home system

Keyup can *suggest* a radio's agency, its kind and its home P25 system from its alias and id.
A suggestion is never applied by itself: it sits beside the real value until an admin accepts
it (which writes `agency_code`, `kind` or `home_system_id`) or rejects it (which is remembered,
so the same value is never suggested for that radio again)
(`backend/app/services/radio_inference.py`).

Two rules, both the deployment's own data:

- **Alias prefix rules** (**Admin → Radios → Alias prefix rules**): "an alias starting with
  `52-` belongs to agency `EXFD`", or "… is a `mobile` radio", for one system or for every
  system. The alias is compared trimmed, with inner spaces collapsed and case ignored. When
  several rules match, the longest prefix wins, and a system's own rule beats a global one of
  the same length; two equally specific rules that disagree suggest nothing. Each rule shows
  how many radios its prefix matches and how many currently carry its suggestion.
- **County-prefixed radio ids** (`radio_id_county_prefix_enabled`, off by default;
  `radio_id_county_prefix_digits`, 2): where the numbering plan starts every seven-digit id
  with its home county's P25 system number, `5212345` is suggested home system 52 when it was
  filed without one. The same setting turns on the suspect-alias rule `county_prefix_mismatch`
  and the import report's quarantine list.

A suggestion only fills a gap: an agency for a radio with none, a kind for an `unknown` one, a
home system for one filed without. Its confidence is `high` for a prefix matched on an on-air
or hand-entered alias, `medium` for one matched on an imported, playlist or recorder alias and
for the county convention, and `low` when the radio's alias names a different county. A home
system is not accepted onto a radio whose id is already filed with that home system on
another row: those two rows are one radio to merge.

The suggestions are refreshed nightly (radios with no agency, and any radio still carrying a
suggestion), after every committed radio list import (the radios it named), after every change
to the prefix rules, and on demand:

```sh
keyup radios infer [--dry-run] [--system "Example System"]
```

The Radios page shows them in the **Suggested** column to signed-in editors, with an accept
check and a reject cross for admins (and `/radios?suggested=agency` narrows the page to them); `GET /api/radios?suggested=agency|kind|home_system` lists the radios that
carry one. `POST /api/admin/radios/suggestions/accept` and `…/reject` take `{"ids": [...]}`
or `{"rule_id": 3}` (or `"county_prefix"`) and an optional `fields` list; the prefix rules are
`GET|POST /api/admin/radios/prefix-rules` and `PATCH|DELETE …/prefix-rules/{id}`. All of it is
staff-only: a guest is never sent a suggestion, under any guest policy.
