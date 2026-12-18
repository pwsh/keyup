# Tone pages: who was paged

The audio pass already finds pager tones in every call (docs/AUDIO.md, ARCHITECTURE §5.5): a
two-tone page shows up as "620 Hz for a second, then 850 Hz for three". The **tone plan** turns
that into *who* was paged. Each entry says which tones one department's pagers answer to; every
call whose tones match is labelled **Paged: Riverbend FD**, can be filtered on, and can raise a
`page` alert seconds after it lands — without waiting for the transcript.

All names below are examples.

## The tone plan

Admin → **Tone plan**. An entry has:

| Field | Meaning |
|---|---|
| Label | What the page is shown as: `Riverbend FD`, `Station 7`. |
| Kind | `two_tone` — an A tone **then** a B tone (Quik-Call II). Order matters: 620 → 850 is not 850 → 620. `warble` — two tones alternating, either order. `single` — one long tone. |
| A / B Hz | The encoder's tones. A warble is stored low then high; a single has no B. |
| Tolerance | How far a recording may drift and still match, default **±15 Hz**. A P25 vocoder moves a tone 5-10 Hz. |
| Scope | Optional system, and within it optionally one talkgroup: the pair means this department only there. Blank is anywhere. |
| Role | `department` names who was paged. `general` is an all-call or alert tone that names nobody — a warble ahead of an ambulance dispatch. |
| Enabled | A disabled entry matches nothing. |

The list shows each entry's page **events** in the last 30 days (tests left out, a page heard on
two channels counted once) and links to those calls.

### How a call is matched

The matcher (`backend/app/audioproc/pages.py`) reads the call's stored tone segments
(`audio_meta.tones`) and takes them in this order, each segment used once:

1. **Warbles**: three or more short segments alternating between two tones (or one tone struck
   three or more times, when the detector only heard the high halves). A warble with a frayed
   half is still one warble.
2. **Pairs**: two consecutive segments, each at least 0.4 s, at least 50 Hz apart, at most 0.4 s
   between them — the detector's own pairing rule. **Stacked pages** (several pairs back to back,
   e.g. 620/850 then 620/750 then a long 995 Hz tone) are matched pair by pair, in the phasing that
   leaves the fewest tones unexplained: `500 700 900 1100` is `500/700 + 900/1100`, never the
   `700/900` straddling them, even when a plan entry is 700/900. A pair no entry
   names is kept as *unnamed*; that is what the suggestions are built from.
3. **Single tones**: what is left, at least 0.5 s, against `single` entries. A lone tone no entry
   names is ignored — that is a console alert beep, not a page.

When two entries fit, the closest wins. A warble followed by a pair is the all-call tone **and**
that department.

### Applying edits to stored calls

New calls are matched as they are processed. Calls already stored keep their old labels until they
are **re-matched**, which reads the tones already on each call — no audio, no ffmpeg, no alerts:

- **Re-match last 30 days** on the Tone plan page (`POST /api/tone-plan/rematch`, `{"days": 30}`, at
  most 31);
- `keyup pages rematch [--since 2026-01-01] [--until …] [--system NAME|ID] [--batch 500]` for any
  range. Only calls with a tone are visited (an indexed set), committed call by call so a live audio
  pass never waits behind a batch, safe to stop and run again. One rematch runs at a time: a second
  one (CLI or button) is refused — `409` from the API — rather than queued.

Deleting an entry leaves its calls' pages in place, unnamed, until the next re-match.

## Suggestions from transcripts

Below the plan, **Suggested entries** lists two-tone pairs no enabled entry names, heard at least
five times in 30 days. For each, Keyup reads the transcripts for the first unit the dispatcher
named after the tones — the first phrase (before a comma or period) ending in *Fire*, *FD*,
*Ambulance*, *EMS*, *Rescue* or *Department*: "Lakeside Fire, LFD 2, respond to…" names
`Lakeside Fire`. It proposes the most common name, with its **confidence** (that name's share
among the transcripts that named anything), the number of page events and a sample transcript.
Low-confidence suggestions are listed too; check the sample before accepting.

**Accept** creates a `two_tone` entry (`source = suggested`) at the median measured tones, and
re-matches the calls that carried the pair. The same list from a shell:

```bash
keyup pages suggest --days 30 --min-count 5          # a table
keyup pages suggest --days 90 --min-count 3 --json   # everything, with samples
```

## Twin pages

A dispatch is often transmitted on two channels at once — a P25 talkgroup and a VHF paging
channel — and recorded twice. When a page is stored, Keyup looks for a page on a **different**
talkgroup or system that started within **`page_twin_window_s`** (default 5 s) and matched the
same entry (or, when one side matched nothing, carried the same tones within 15 Hz). Both get the
same `event_id`. Whichever copy arrives second does the linking.

- The call page shows **Also heard on** with a link to the other copy.
- Counts on the Tone plan page count events, not copies.
- A page alert rule fires **once per event and department**: the second copy is stepped over,
  unless it caught a department the first did not — then it alerts for that department alone. A
  delivery that failed does not count, so the second copy is a second chance; once it gets
  through, the first copy's retries stop.
- The same holds for two recorders' copies of the *same* transmission: when a better copy takes the
  primary row (docs/RECONCILIATION.md), it inherits the page event of the copy it displaced and
  announces nothing that copy already did. Counts and suggestions skip the displaced copies.

## Test pages

A weekly pager test should not wake anybody. Two settings (Admin → Settings → **Pages**):

- **`page_test_windows`** — when the test runs, local time (`TZ`): comma-separated
  `<day> HH:MM-HH:MM`, default `sun 09:50-10:20`; an end before the start crosses midnight
  (`sat 23:50-00:10`). A page inside one is marked a test when it is
  stored, and a page rule with *skip tests* on does not fire.
- **`page_test_pattern`** — a case-insensitive regex, default `pager test`. When the transcript
  arrives and matches, the call's page event is marked a test. The alert has already gone out by
  then; the mark is for the call list (the chip reads "(test)") and the counts.

## Page alerts

Alerts → New rule → kind **page**. It fires on `call.paged`, which the audio pass raises the
moment a *live* call's tones match a named entry (not for a reprocess, a backlog upload or
anything older than 30 minutes; 45 when the worker stopped with the page in flight).
A page raised while the worker restarts is sent when it is back, and a failed delivery is
retried for about 15 minutes. Options:

| Option | Default | Meaning |
|---|---|---|
| Departments (`filters.entry_ids`) | none | Fire only for these entries. None = any **department** page. |
| Include all-call tones (`include_general`) | off | Also fire on `general` entries. |
| Skip pager tests (`skip_tests`) | on | Stay quiet inside a test window. |
| `system`, `talkgroup_ids` | — | As for every other kind. |

The title reads `Paged: Riverbend FD, Station 7 — FIRE DISPATCH`; the body lists the measured
tones (and the transcript, if one is already there). Set the **cooldown to 0** (the form does when
you pick the kind): a cooldown would swallow the second department paged a minute after the first.

### To another system

The outbound webhook (docs/WEBHOOKS.md) has a `call.paged` event: the same moment, the call with its
`pages`, plus a `page` block (`event_id`, `twin_call_id`, `new_entry_ids`, `is_test`). It is queued,
retried and signed like every webhook event, and it is sent for every matched live page — the
alert-rule options above do not apply to it; the receiver filters. Tick `call.paged` in
`webhook_events` to receive it.

## Searching

- Calls rail: **Named pages** (`?paged=true`) and **Paged** — pick departments
  (`?paged_entry=3&paged_entry=4`). Both work on every endpoint that takes the call filter, the live
  feed included.
- Every call row carries `pages`: `[{entry_id, label, role, kind, start_s, a_hz, b_hz, is_test, event_id}]`;
  `GET /api/calls/{id}` adds `page_twins`.

## API

| Route | |
|---|---|
| `GET /api/tone-plan` | the plan, with 30-day counts (readable like the archive; `notes` and `source` only for admins) |
| `POST /api/tone-plan`, `PATCH`/`DELETE /api/tone-plan/{id}` | edit (admin) |
| `POST /api/tone-plan/rematch` | re-match the last `days` (admin) |
| `GET /api/tone-plan/suggestions?days=30&min_count=5` | suggestions (admin) |
| `POST /api/tone-plan/suggestions/accept` | `{label, a_hz, b_hz[, tolerance_hz, role, system_id]}` (admin) |

## Seeding a plan

```bash
TOKEN=kup_…   # an admin token
add() {
  curl -s -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
    -d "$1" http://keyup.example/api/tone-plan
}
add '{"label": "Riverbend FD", "kind": "two_tone", "a_hz": 620, "b_hz": 850}'
add '{"label": "Station 7", "kind": "two_tone", "a_hz": 620, "b_hz": 750}'
add '{"label": "All-call", "kind": "warble", "a_hz": 470, "b_hz": 880, "role": "general"}'
add '{"label": "Long tone", "kind": "single", "a_hz": 995, "role": "general"}'

# then label the calls already stored, and see what is still unnamed
keyup pages rematch --since 2026-01-01
keyup pages suggest --days 90
```
