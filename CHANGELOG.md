# Changelog

All notable changes to Keyup are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). While the version is 0.x, a minor release may change
defaults or the API; such changes are listed under **Changed**.

## [Unreleased]

## [0.3.5] - 2026-12-25

### Security

- Export bundles (`/api/exports`) can only be listed, read and downloaded with the `read` scope. While
  guests could read the archive they could also reach bundles, which hold what the signed-in creator
  sees: radio names, notes and hidden talkgroups.

### Fixed

- Auto-play of new calls plays every call. One that arrived while another was playing was never
  played, and with continuous playback on the player went back to older calls instead. Up to 20 calls
  wait their turn; encrypted calls and backlog uploads are skipped.
- Auto-play carries on when you leave the Live page, with the same filters.
- A new call is played with leveled audio and softened tones. Auto-play waits one second for that copy,
  and browsers no longer keep the original recording in its place for up to a year.
- Choosing another call while one is still loading no longer stops playback.
- A slow audio or export download no longer holds a database connection that uploads need, and at most
  four guest exports stream at once.
- An export bundle cut short by a restart is marked failed and its partial file deleted. It stayed
  "running" for ever.
- A call recorded twice is no longer uploaded twice to Broadcastify or OpenMHz when the better copy
  arrives after the first was sent and is itself already waiting to be sent.
- A page is no longer lost to a passing database error: matching the tones to a department is tried
  a second time, and a page that still cannot be stored is reported under Activity.
- A watched file that fails on a database rule is recorded as failed, and can be retried. It was
  recorded as already ingested.
- `webhook_call_scope = live` also sends calls pushed as `urgent` or with a numeric priority in the
  live range.
- Scheduled work that starts a few seconds late on a busy machine runs instead of being skipped.

### Added

- `keyup-audio-backup.timer` copies the recordings to another disk or machine every night, and the
  `audio_backup_stale` health alert says when it stops (`docs/OPERATIONS.md` §7.2).
- `npm run e2e:phone` tests listening in the browser engines phones use, with their autoplay rules
  on. It needs no running archive and is part of CI.

### Changed

- The worker's log no longer has two lines for every scheduled run, about nine tenths of it.
- The database connection pool grows with `STT_WORKERS`.

## [0.3.4] - 2026-12-23

### Fixed

- A watched folder removed at the moment the file watcher starts (an empty day that retention
  deletes) no longer stops the watcher from starting.

### Changed

- FastAPI 0.168, Starlette 1.11, uvicorn 0.58, httpx 0.29, watchdog 7.1 and zeep 5.0. The API is
  unchanged.
- Development tools: TypeScript 7.1, Biome 2.6, Playwright 1.66, jsdom 31.2 and jest-dom 8. jsdom
  31.3 waits for a Vitest that can read its blobs.

## [0.3.3] - 2026-12-22

### Security

- **The worker no longer logs credentials that travel in a URL.** It logged the full address of
  every request it made. With Broadcastify owner statistics switched on, that included the
  account's username and password, once per poll; webhook and upload addresses were logged the
  same way. Those lines are gone, and a login in any other logged URL is masked. **If you use
  Broadcastify owner statistics, change that password after upgrading**, and remove any copies
  of the worker's old log.
- parse5 updated (denial of service; used only by the frontend's tests).

### Fixed

- An encrypted call that a recorder sent twice was stored and announced twice. It has no audio
  to compare, so the two are now matched on their times, frequency and radio.
- A health or disk alert was lost if the worker stopped while sending it. It is now sent after
  the restart, if the condition still holds.
- One recording waiting for its last automatic retry no longer raises "live transcription is
  behind", and one or two deliveries that a receiver refuses no longer report the webhook
  endpoint as down.
- nginx no longer writes a temporary file, and a warning, for each recorder status post.

### Changed

- Container logs are bounded: five files of 50 MB per container, set with `LOG_MAX_SIZE` and
  `LOG_MAX_FILES`. Docker's default kept everything. Upgrading recreates every container,
  the database's included; its data is in a volume and is not affected.
- Minor and patch updates to 31 Python and 21 frontend packages.

## [0.3.2] - 2026-12-20

### Security

- The backend image no longer carries pip (25.0.1 had published advisories), the copy of pip
  that `ensurepip` bundles, or hatchling and the four packages only it needs (pathspec, pluggy,
  trove-classifiers, tomlkit). They were needed only to build the image; nothing installs at
  run time. `packaging` stays, because zeep imports it when it is there.

## [0.3.1] - 2026-12-20

### Security

- **orjson removed.** `orjson.dumps` has heap buffer overflows with no fixed release
  (CVE-2026-111186, CVE-2026-120506); keyup used it for every JSON response, the live feeds and
  the exports. JSON is now written by the standard library through `app.jsonutil`, which keeps
  orjson's output: compact, UTF-8, ISO 8601 dates, UUIDs and enums as values, NaN and Infinity
  as `null`. Desired-state revision hashes are unchanged. The one visible difference: a float
  with a small exponent reads `1.5e-07` instead of `1.5e-7`.
- certifi 2026.11.20 (drops the emSign intermediates with compromised keys, CVE-2026-144304) and
  opentelemetry-api 1.46.2 (quadratic `traceparent` parsing, CVE-2026-126360). The optional
  OpenVINO image also moves filelock to 4.7.0.

## [0.3.0] - 2026-12-18

### Added

- A **default listen**: the new runtime setting `default_listen_categories` (Admin → Settings →
  Listening, default `law,fire,ems,multi,interop`) is the set of talkgroup categories Live and
  Calls show when the URL names none. `GET /api/auth/me` carries it for every visitor, guests
  included. The backfill, the list and the live feed all honour it. `category=all` in the URL
  shows every category, the same way `audio=all` works for the audio-only toggle. In the Calls
  rail, clearing the categories or pressing **All categories** writes it, and the reset button
  returns to the default listen. The default counts as one active filter, the rail names the
  categories, and Live has a **Default listen** chip that widens to every category and back.
  `all` as the setting's value turns the default off. Search and the other pages are unchanged.
- **Incident review** on the Calls page. With a time window, the rail's talkgroup picker lists
  only the talkgroups heard in it, busiest first, with their call counts (asked without the
  category and talkgroup filters, so a channel outside the default listen still shows). Selected
  talkgroups stay listed even when silent, and a **Show all talkgroups** switch brings back the
  full directory. Selected talkgroups appear as chips above the results, each with an × that
  removes it, and a call row (or card) can **Remove this talkgroup**. Removing the last one
  returns to the default listen when picking it had cleared the category filter.
- `GET /api/calls/transcript?format=txt|html`: a readable transcript of the filtered calls, oldest
  first, one line per call with time, talkgroup, radio, duration and text. A call without text
  keeps its line and says why. `html` is a printable page whose lines link to their calls. The
  Export menu gains **Transcript (text)** and **Transcript (printable)**. Guest visibility and the
  row cap are the CSV export's; a capped transcript says so in its header. An open window is
  pinned to the request time, and the printable page is served with a restrictive
  `Content-Security-Policy`.
- `GET /api/calls/facets?dimensions=talkgroup,hour` computes only the dimensions named (default:
  all); `incomplete` then speaks only for those.
- The audio bundle now carries `transcript.txt` and `transcript.html` and names its recordings in
  incident order (`audio/0001_140217_FIRE-DISPATCH_<id>.mp3`, the sequence widening past 9,999). `calls.csv` and `transcripts.json`
  are unchanged.
- `keyup orphan-audio` reports uploaded recordings under `uploads/` that no call row names
  (left by a crash between the file write and the commit): counts, bytes, days and paths. Files
  under 24 hours old are ignored. It deletes nothing.
- Health alerts for work that failed for good: `stt_failed`, `audio_failed`, `webhook_failed` and
  `export_failed` are raised when at least `health_failed_jobs` (10) of one kind failed in the
  last `health_failed_window_hours` (24), and clear by themselves. Rows parked earlier do not
  count. `webhook_failed` also reports an endpoint that has accepted nothing for 30 minutes. A
  `health` rule with no pattern hears the new checks too. 0 turns them off. Guests see that a check is
  raised but not its numbers.
- Search can order its results: **Best match**, **Newest first** or **Oldest first**, beside the
  count. The choice is in the URL (`order=newest`), so links and saved searches keep it.
  `GET /api/search` takes `order=best|newest|oldest` (default `best`, anything else is a 422).
  The time orders answer a `next_cursor`, which an arriving call cannot shift. A time-ordered
  page that takes over 12 s is a 422 that says how to narrow it. No new index.
- `GET /api/auth/me` carries `tz`, the deployment's time zone.

### Changed

- Live and Calls now open on the emergency services only. Channels with another category or
  none (aviation, transit, public works) are still recorded, transcribed and searchable, and
  they are one click away. The "Filter the calls page" links on talkgroup, radio, call and
  tone-plan pages ask for `category=all`, so a picked channel is never hidden by the default.
  Picking a talkgroup in the rail that the category filter hides clears that filter.
- The web app shows every time on the site's clock (`TZ`), not the browser's. The server already
  cut dates, the time of day and the day of the week on it, so a reader in another zone saw a
  call filtered to 22:00 listed as 20:00. Nothing changes for a reader in the site's zone. Set `TZ`
  if you never have: the default is UTC, and the app now shows it.
- `dow` together with a time window that crosses midnight now means the day the window starts:
  Friday with 22:00 to 02:00 is Friday night, the first hours of Saturday included. It used to
  match the small hours of Friday instead. This applies to the API, saved searches and feeds too, and the `dow` facet counts the same way.

### Fixed

- Player on iPhone: with Normalize on (the default), calls played in silence while the bar
  showed them playing. The leveling graph's audio context was built on page load and woken
  from effects, both outside a tap, which WebKit refuses, and a context `interrupted` by a
  screen lock or app switch was never woken. The context is now built and woken inside a
  tap (every tap, Normalize on or off), and a call that starts while it cannot run shows
  "Tap to enable audio" instead of playing silently.
- Player on iPhone and iPad: Normalize is now unavailable there, and nothing is routed
  through Web Audio. iOS feeds a media element's source node only silence (measured: the
  element playing, the context running, -inf dBFS into the graph), and a claimed element
  cannot be released, so every call played silently. The Processed copy is already leveled.
- Transcription: an STT server answering HTTP 5xx to most requests no longer fails jobs for
  good as bad recordings. 5xx answers, give-ups after retries, refused or dropped connections
  and 401/403/407/408/429 now count as an outage, so the job parks as `backend_unavailable`
  and is requeued once a backend is healthy. A job is failed as the recording's fault only
  when two backends that are serving other calls (at least 3 successes in 10 minutes and an
  80 % success share) both fail on it. A deployment with one backend needs a definite
  rejection from it (a 4xx bad request or a decode error), never a timeout.
  `keyup requeue-outage-failures [--apply]` requeues the jobs the old rule failed.
- Transcription no longer runs before the audio pass. While the audio stage is on, a job
  whose call has an audio job open waits up to 5 minutes for it, so the no-speech check
  sees the pass's verdict. When the pass finds no speech or only static, it cancels any
  open transcription and demotes an engine transcript: the call goes to `skipped` with no
  text, and a pending `call.transcribed` webhook is withdrawn. Hand-edited transcripts are
  kept. `keyup demote-nospeech-transcripts [--apply]` fixes calls already stored.
- Reconciliation no longer merges distinct transmissions. Two different recordings from the
  same receiver (`source_instance`) and site, a clear and an encrypted call, and, on the
  `short-call` and `fragment inside` rungs, two different known frequencies at the same site
  are never one transmission. Copies from two sites may still differ in frequency, because a
  multi-site system carries one call on a different channel at each site. Identical bytes from one receiver still count as a retransmit.
  `keyup unmerge-same-instance [--apply]` frees the calls the old rules hid. It looks at the
  whole history, sends no `call.new` or webhooks for old calls, and their requeued
  transcriptions finish without `call.transcribed`.
- Admin → Transcription: **Requeue N failed** requeued only the failed jobs on the loaded
  page (at most 100). It now requeues every failed job, its label shows the true total, and
  above 1,000 it asks first. `POST /api/admin/jobs/requeue` without `job_ids` works through
  them 1,000 per transaction and still answers `{"requeued": n}`.
- Alerts on calls (page, keyword, regex, talkgroup, radio, emergency) survive a worker restart, a
  dropped database connection and a failed delivery. Events wait in the new `alert_events` table
  until the rules have been run on them, and a failed delivery is retried after 15 s, 1, 3 and 10
  minutes, in the same Notification log row. A rule alerts once per transmission, so
  re-transcribing a call does not alert again. Nothing from before the upgrade is alerted on.
  **Migration `d8f3a6c12e57`** (one new table, two columns on `notifications`; additive and quick).
- Alert rules no longer fire on backlog or bulk uploads, on another recorder's copy of a call, or
  on calls more than 30 minutes old (a late transcript, a re-transcribe of an old call).
- Restarting the worker no longer strands the jobs it was running for 10 to 35 minutes. A stopping
  worker puts them back within 5 s, and a starting one takes over the jobs of one that was killed,
  without touching a second worker's. `compose.yaml` allows the worker 30 s to stop instead of
  Docker's 10. A tone page in flight at a restart is still announced, up to
  45 minutes after the call.
- A transcription or audio job that outlives its worker, or whose transcript cannot be stored,
  counts an attempt and parks as `failed` at the cap. It used to go round for ever.
- Transcription under a deep queue: a job that finds every backend full takes whichever frees a
  slot first, not the slowest backend's, and spends no attempt if none does. A skipped job no longer idles
  its thread for up to 10 s, and one locked call row no longer stops every thread from claiming.
- A call that became another recorder's copy while it was being transcribed no longer sends
  `call.transcribed`; the primary sends its own. One that did so during its audio pass still sends
  `call.paged`, unless another copy already announced the page.
- The audio of a Record-off talkgroup is kept until the call's audio job has finished, so its
  tones are always looked at.
- Audio processing no longer fails on a near-silent call with "Value inf for parameter 'offset'
  out of range". `keyup process-audio --retry-failed` requeues the jobs that did.
- Uploads: a fault on Keyup's side no longer reads as a bad recording. An ffprobe that timed
  out, could not start, was killed or is not installed, a disk read error and an internal
  error now answer `500 import failed: …`, which recorders retry; they used to answer
  `400 incomplete call data: no audio`, on which a recorder deletes its copy. Audio that really
  is not audio is still a 400.
- Uploads: a **live** push whose `dateTime` is out of range (before 2000, or over a day ahead)
  is stored instead of refused with a 400. It takes the recording's own time when that is
  credible, else its arrival, and keeps the rejected number in `raw_meta.dateTimeRejected`. A
  backlog push is still refused. docs/RECORDERS.md now lists what each answer means to a
  recorder.
- Uploads: a pushed second copy that reconciliation makes the primary (a better recording from
  another receiver) now emits `call.new` and the `call.stored` webhook, once. The live lists
  dropped the old copy and showed nothing until the new one was transcribed.
- Uploads: a deep transcription queue no longer refuses live calls. A live push used to get a
  429 once 5,000 live jobs were waiting, so an STT outage of a few hours stopped storage and
  pager-tone detection too. Now only a disk under its free-space floor refuses a live push; the
  call is stored and its transcript waits. Backlog flow control is unchanged. The setting
  `upload_max_queue_live` (`UPLOAD_MAX_QUEUE_LIVE`) is gone; a stored value is ignored.
- Uploads: the audio file and its directories are fsynced before the call row commits, so a
  power loss after the recorder was told "imported" can no longer leave a row pointing at a
  truncated or missing file. A disk error while receiving now answers `500 import failed: …`
  with the temp body removed.
- Webhooks: a consumer that is down no longer loses events after 7.5 minutes. A connection
  error, a 502, 503, 504, 408 or 429 now pauses the endpoint (30 s, doubling to 5 min, one probe at a
  time) instead of spending the attempts of every waiting delivery, and a delivery is given up
  by age: `webhook_max_age_hours` (`WEBHOOK_MAX_AGE_HOURS`, default 24) replaces
  `webhook_max_attempts`, whose stored value is ignored. A later event for a call never
  overtakes an earlier one that is being retried. Deliveries parked before this release stay
  parked. A plain 500 for one delivery no longer holds up the others: it is retried by itself and
  parked after 8 tries, and only three different deliveries failing in a row count as an outage.
  `GET /api/admin/webhooks` reports `max_age_hours` in place of `max_attempts`.
- OpenMHz exports: an upload whose answer was lost no longer ends as `failed` because the
  "did it land?" lookup was refused. OpenMHz's public read API now sits behind a Cloudflare
  browser check and answers every automated client with a 403, so that lookup never worked. A
  failed lookup no longer spends an upload attempt; after four unanswered lookups the row is
  `skipped` with the reason `uncertain: …` and an `export.uncertain` activity warning. Nothing
  is posted twice: an uncertain copy also blocks its replacement after reconciliation, and an
  ambiguous row stays with the copy that was sent. Admin → Exports shows the day's count as
  **Uncertain (24 h)**. Rows already `failed` are left alone.
- Health and disk alerts are sent again, every 15 minutes, when their delivery failed, for as
  long as the condition lasts. An alert relay that was unreachable at the moment a disk crossed `critical`
  used to mean nobody was ever told.
- Midnight: **Today** and **Yesterday** are the site's calendar days, sent as dates. Yesterday was
  wrong around a clock change. Calls, Live and Search left open move on to the new day by
  themselves, and a call card from before midnight gains its date. The time-of-day slider can
  set an overnight window (it refused to let the ends cross) and can return to the end of the
  day (its top was 23:45). A window ending at 23:59 includes the day's last minute. The feed
  statistics' "daily history from" date was a day early west of Greenwich.
- Live: the busiest-channel chips no longer move while calls arrive or when one is tapped. They
  are ranked once, by counts from `/calls/facets`, instead of by up to 500 full calls fetched
  again on every filter change.
- Calls no longer opens nearly empty when a live call arrives before the first page has loaded,
  as it can on a slow connection. The page was dropped and only the live calls showed.
- A `cursor` whose call id is out of range is a 422 like any other bad cursor, not a 500.
- Player: every button is a 44 px target up to 767 px. From 640 px they shrank to 36 px or less.
  The × on a selected talkgroup's chip does the same.

## [0.2.0] - 2026-11-24

### Added
- Tone pages (docs/TONE_PAGES.md): a **tone plan** (Admin → Tone plan, `/api/tone-plan`) of
  two-tone pairs, warbles and long tones per department. The audio pass matches each call's tones
  against it (stacked pages pair by pair, ±15 Hz by default) and stores the result in the new
  `call_pages` table; call rows carry `pages` and show a "Paged: …" chip, and the call filter
  takes `?paged=true` and `?paged_entry=<id>`. `keyup pages rematch` (and a button) re-applies the
  plan to stored calls from their saved tones, without reading audio.
- A `page` alert kind, fired on the new `call.paged` event as soon as the audio pass recognises a
  live page — before transcription. Scope by entries, include all-call tones or not, skip pager
  tests (default on). The same page heard on two channels (a P25 talkgroup and a VHF channel
  within `page_twin_window_s`, default 5 s) is one page event: linked on the call page ("Also heard
  on"), counted once, and alerted once.
- A `call.paged` outbound webhook event (docs/WEBHOOKS.md): queued, signed and retried like the
  others, at the moment the audio pass matches a live page, with the call's `pages` and a `page`
  block (`event_id`, `twin_call_id`, `new_entry_ids`, `is_test`). Every call payload now carries
  `pages` (empty until tones are matched), so `call.transcribed` reports a pager-test mark that
  the transcript added.
- Pager-test marking: `page_test_windows` (default `sun 09:50-10:20`, local time, may cross midnight) and
  `page_test_pattern` (default `pager test`, matched against the transcript when it arrives).
- Suggested tone-plan entries from transcripts: unnamed pairs heard often enough, with the unit the
  dispatcher named after the tones and a confidence (`keyup pages suggest`, Admin → Tone plan).
- Per-system transcription settings: a prompt lead, the system's own vocabulary, a switch that
  keeps the archive-wide vocabulary (other systems' talkgroups, the unit roster, radio aliases,
  places) out of its prompt, and hotwords. Edited in the system dialog on the Sites page, through
  `PATCH /api/systems/{id}` or with `keyup system-stt`. A system with none of them set gets the
  same prompt as before. See docs/STT.md, "Per-system prompts".
- A system can have a default audio profile, used for calls whose talkgroup has none.
- A built-in `AM airband` audio profile (voice band-pass, hiss denoise, gentle gate). It is not
  assigned to anything.
- Per-system export destinations: a system may carry its own Broadcastify Calls account
  (API key + system id) and its own OpenMHz short name + API key, set in the system's
  *Export destinations* on the Sites page (admin only; keys are write-only). Each talkgroup
  gains a Broadcastify slot, sent as `tg` for a conventional channel.
- The Broadcastify Feed has its own system list (`export_broadcastify_feed_systems`); blank
  follows the Calls list as before, `all` streams every system, conventional ones included.
- Radio alias provenance: every radio alias records where it came from (`manual`, `talker` —
  promoted from an on-air talker alias, `import`, `playlist`, `recorder`) and a confidence.
  Shown as a source badge on the radio card and returned by the API.
- Radio list import (docs/RADIO_IMPORT.md): a CSV or sdrtrunk playlist of radio ids and names
  fills in the aliases of radios this archive has heard. Dry run with a report, then commit,
  revert, re-runnable and committed a chunk of radios per transaction. `keyup radios import`,
  Admin → Radios → Import a radio list. An import never creates radios that were never heard.
- On-air alias promotion: talker aliases a radio sends are promoted to its alias
  (`alias_promote_enabled`), holding back truncated names and names several radios share;
  `keyup radios promote-aliases --dry-run` previews the verdicts.
- Radio sightings: the sites and talkgroups each radio was heard on, derived from calls and
  kept `radio_sightings_keep_days` (365); "Where heard" and "last heard" on the radio page,
  roaming radios on the Sites page, `keyup radios backfill-sightings`.
- Suggestions only, never applied by themselves: agency and county inference for radios
  (`keyup radios infer`), a suspect-alias report (`keyup radios suspect-aliases`, Admin →
  Radios) and a neighbouring control-channel cross-check against RadioReference.
- `guest_radio_visibility` (`public` | `on_air_only`, the default | `hidden`) decides which radio
  aliases a signed-out visitor sees; roster callsigns follow the same rule.

### Changed
- `call.paged` is a new event on the live feed (`/api/live`, SSE) carrying the updated call row.
- `use_hotwords` on a transcription backend is honoured by the `openai_compatible` and
  `faster_whisper_local` kinds too, and is off by default.
- On a conventional system, an upload for a talkgroup with Record and Transcribe both off (and no
  export selecting it) is acknowledged and not stored, since the recorder cannot be told to skip it.
- An audio profile that a system uses as its default cannot be deleted.
- Conventional calls (non-trunked systems, or calls the recorder marks `nbfm` or `am`) are
  never sent to the global Broadcastify Calls or OpenMHz account; they go only to their own
  system's destination. OpenMHz previously accepted them under the global short name.
  Trunked systems are unchanged unless they set a destination of their own.
- AM calls are recognised as analog alongside NBFM.
- New talkgroups on a conventional system without its own Calls account start with the
  Calls checkbox off; the OpenMHz system list on the Exports page is a picker.
- New ledger skip reasons: `no_bcfy_slot` and `no_destination`. Every exporter still ships
  disabled.

### Fixed
- Applying an audio profile re-rendered calls on every system that used the same tgid. It now
  selects calls by talkgroup row.
- On iPhone, the first tap on a Calls row played the call silently.
- ntfy alerts whose title or tags carry a non-ASCII character (the em dash in a "Paged: …"
  title, an accented talkgroup alias) failed with `UnicodeEncodeError` and were never sent.
  Such header values are now sent as RFC 2047 encoded-words, which ntfy decodes.

## [0.1.1] - 2026-11-11

### Changed
- Calls from trunkd's analog conventional channels keep their `mode`, `decoder`, `tone` and signal fields;
  a system first created by such a call is recorded as NBFM, and Broadcastify Calls never receives analog calls.
  The call page shows the channel's mode and tone.
- The backup health check and the backup script now default to the same folder (`/srv/keyup/backups/db`).
- `OV_MODEL` defaults to `OpenVINO/whisper-medium-fp16-ov`.
- Documentation: generic migration guide, corrected commands, fuller recorder-scope route list.

## [0.1.0] - 2026-11-11

### Added
- First public release: call ingest from sdrtrunk and Rdio-Scanner-compatible recorders,
  transcription (local CPU, GPU or an OpenAI-compatible server), a REST and WebSocket API, the web
  archive, alerts, reconciliation of duplicate recordings, and optional exports to Broadcastify and
  OpenMHz and directory sync from RadioReference (all off by default).
- Licensed under AGPL-3.0-or-later; third-party licences are listed in `THIRD-PARTY.md`.
