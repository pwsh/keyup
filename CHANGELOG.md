# Changelog

All notable changes to Keyup are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). While the version is 0.x, a minor release may change
defaults or the API; such changes are listed under **Changed**.

## [Unreleased]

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
