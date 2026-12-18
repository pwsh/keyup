# Links and outbound webhooks

Two generic features for tying the archive to another system — a CAD or calls-for-service
application, an incident tracker, a case-management tool, or a script of your own:

- **Links** record that a call (or a whole conversation) belongs to a record over there.
- **Outbound webhooks** tell that system when something happens here, instead of it polling.

Both work with the ordinary API: reads are open by default, and every write needs an API token
(`docker compose exec api keyup token create <name> --scopes read,write`, sent as
`Authorization: Bearer kup_…`). The full schema is at `/api/docs` and `/api/openapi.json` on your
own deployment.

## Links — `/api/links`

```json
POST /api/links
{"call_id": 5894, "source": "cad", "external_id": "2026-000123",
 "link_confidence": "probable", "link_method": "time+agency", "link_note": "…"}
```

- `source` names the system that owns `external_id` (`cad`, `manual`, anything you choose). Re-posting
  the same `(source, external_id, call_id|conversation_id)` updates the confidence and note rather
  than creating a duplicate.
- `source`, `link_confidence` and `link_method` default to `manual`/`strong`/`manual` — a person's
  confident assertion — **only for `source=manual`**. Any other source must say how sure it is, or the
  request is a 422 naming the missing fields.
- `GET /api/links/{source}/{external_id}` returns every linked call (with audio URLs) for one outside
  record, in time order, so the other system can render confirmed audio without searching again.
- `GET /api/links?source=…&external_id=…&call=…&conversation=…` lists links (paged, `X-Total-Count`);
  `DELETE /api/links/{id}` removes one.
- The call page shows a call's links in its "External links" card.

`GET /api/timeline?from=…&to=…` is the companion read: compact per-minute activity for a window,
for a sparkline beside an incident.

## Outbound webhooks

Polling `/api/calls` on a timer is a query a minute for the times when nothing happened, and holding
`WS /api/live` open makes the consumer's own uptime decide whether it hears about a call at all. A
webhook is the third answer — keyup remembers what it owes and keeps trying.

**Off unless somebody turns it on.** In Admin → Settings → Webhooks (or `WEBHOOK_*` in the
environment) set `webhook_url`, tick the events, and set `webhook_secret`. A blank URL or an empty
event list means nothing is ever queued. The secret is write-only: it can be set, replaced and
cleared, never read back — reads of the archive are open by default, and a signing key that could be
read is one anybody who can see the site could forge with.

`webhook_call_scope` decides which calls are worth a delivery: `all`, `live` (only calls that arrived
as live traffic, so an archive migration is silent), `linked` (only calls that already carry a link),
or `live+linked`. Link events are never filtered by it.

Each delivery is a JSON `POST` with three headers:

| header | meaning |
|---|---|
| `X-Keyup-Event` | `call.stored`, `call.transcribed`, `call.paged`, `link.created`, `link.deleted` |
| `X-Keyup-Delivery` | this delivery's id — also in the body, so either is enough to dedupe on |
| `X-Keyup-Signature` | `sha256=<hex>`, HMAC-SHA256 of the **exact request bytes** under `webhook_secret`. Absent when no secret is set |

Verify it before trusting the body — compare with `hmac.compare_digest`, never `==`:

```python
expected = "sha256=" + hmac.new(SECRET.encode(), request.body, hashlib.sha256).hexdigest()
if not hmac.compare_digest(expected, request.headers.get("X-Keyup-Signature", "")):
    return HttpResponse(status=401)
```

Answer **2xx** and keyup is done with it. Answer a **4xx** (other than 408 or 429) and the delivery
is parked as `failed` at once: you have refused it, and sending it again will not change that.

**While you are down, deliveries wait.** If you cannot be reached, or answer 502, 503, 504, 408 or
429, keyup stops sending and tries one delivery after 30 s, then 1, 2 and 4 minutes, then every 5 minutes.
When one gets through, the rest follow, `WEBHOOK_BATCH_SIZE` (20) every few seconds. A delivery
not accepted within `webhook_max_age_hours` (24) of its event is parked as `failed`; it is not sent
late by itself.

**A plain 500** (or any other 5xx) is first taken to be about that one body: the delivery is tried
again by itself with a widening wait, the others keep flowing, and after 8 such answers it is parked
as `failed`. When three different deliveries in a row get one, it is treated as downtime, as above,
and nothing is parked for it while you are accepting nothing.

Deliveries go out **one at a time**. Events about one call keep their order, whatever was retried:
`call.transcribed` waits while that call's `call.stored` is still undelivered. Events about
different calls may arrive out of order after a retry.

`call.stored` fires when the recording is in the archive and playable — *before* transcription, so a
consumer that wants the audio does not wait on an engine. `call.transcribed` fires when text exists.

```jsonc
// X-Keyup-Event: call.stored   (call.transcribed is the same shape, with the transcript filled in)
{
  "delivery_id": 4192,
  "event": "call.stored",
  "at": "2026-08-29T14:17:04.881233+00:00",
  "call": {
    "id": 5894,
    "system": "Example System", "site": "Central",
    "tgid": 1601, "talkgroup_id": 31, "talkgroup_alias": "EXAMPLE LAW 1",
    "talkgroup_ids": [1601],
    "category": "law", "service_tag": "Law Tac", "agency_code": "EXPD1",
    "radio_id": 812, "unit_id": "E1",
    "started_at": "2026-08-29T19:17:03+00:00", "started_local": "2026-08-29T14:17:03",
    "duration_s": 3.2, "call_type": "group",
    "emergency": false, "encrypted": false,
    "ingest_source": "trunkd", "ingest_priority": "live",
    "transcript_status": "pending", "transcript_text": null, "transcript_quality": null,
    "pages": [],
    "url": "https://keyup.example.com/calls/5894",
    "audio_url": "https://keyup.example.com/api/calls/5894/audio"
  }
}
```

`call.paged` fires when the audio pass matches a **live** call's tones to the tone plan
(docs/TONE_PAGES.md) — typically 10–30 s after the call starts, before any transcript. It is the
push form of a department page: no polling, and the queue's retries and signature apply as to every
other event. It is not sent for an archive call, a call older than 30 minutes, a call whose pages were
already stored (a reprocess or `keyup pages rematch`), or a call whose tones matched no enabled entry.

```jsonc
// X-Keyup-Event: call.paged   ("call" is the call.stored shape; "pages" is filled in)
{
  "delivery_id": 4201,
  "event": "call.paged",
  "at": "2026-08-29T14:30:22.004118+00:00",
  "call": {
    "id": 5910, "tgid": 1801, "talkgroup_alias": "EXAMPLE FIRE DISPATCH",
    "started_at": "2026-08-29T19:30:01+00:00", "tone_detected": true, "alert": true,
    "transcript_status": "pending", "transcript_text": null,
    "pages": [
      {"entry_id": 3, "label": "Riverbend FD", "role": "department", "kind": "two_tone",
       "a_hz": 621.4, "b_hz": 849.8, "start_s": 0.42, "page_at": "2026-08-29T19:30:01.420000+00:00",
       "event_id": 5910, "is_test": false}
    ],
    "…": "every other call.stored field"
  },
  "page": {"event_id": 5910, "twin_call_id": null, "new_entry_ids": [3], "is_test": false}
}
```

- `call.pages` lists every page heard in the call, in order. A tone pair no entry matched is listed
  with `entry_id` and `label` null. `role` is `department` or `general` (an all-call or alert tone).
- **One page heard on two channels** (a P25 talkgroup and a VHF channel carrying the same dispatch)
  is two `call.paged` deliveries, one per call, sharing `page.event_id` — the id of the copy stored
  first. Count pages by `page.event_id`, not by delivery. On the second copy `twin_call_id` names
  the first, and `new_entry_ids` holds only the entries the first did not already carry.
- `is_test` is true inside `page_test_windows` (the weekly pager test). A transcript that says
  "pager test" marks the page a test only **after** `call.paged` went out; the mark arrives on that
  call's `call.transcribed`, whose `call.pages` carries the updated `is_test`.

Every call payload carries `pages`: an empty list until the audio pass has matched tones, so
`call.stored` almost always has `[]`.

```jsonc
// X-Keyup-Event: link.created   (link.deleted is the same shape, sent just before the row goes)
{
  "delivery_id": 4193,
  "event": "link.created",
  "at": "2026-08-29T14:22:10.104881+00:00",
  "link": {
    "id": 77, "source": "cad", "external_id": "2026-000123",
    "call_id": 5894, "conversation_id": null,
    "link_confidence": "probable", "link_method": "time+agency",
    "link_note": "…", "created_by": "token:cad",
    "url": "https://keyup.example.com/calls/5894"
  }
}
```

The `url` and `audio_url` links are built from `PUBLIC_BASE_URL`.

Two properties worth building against. **The body is frozen when the event happened** — a retry
three hours later re-sends what was true then, not a re-read of the row now, which is what makes
this an event log and what lets a delivery outlive the call being deleted by retention. And
**`ingest_priority` is on every call payload**: a `backlog` or `bulk` event is an archive migration
replaying old traffic, not news. `?priority=live|backlog|bulk` filters the same way anywhere the
call filters are accepted.

`GET /api/admin/webhooks` shows the switch, the queue tallies and the last deliveries with the error
each one hit (URLs scrubbed out — a delivery URL can carry a token in its path).
`POST /api/admin/webhooks/deliveries/{id}/retry` puts a parked one back at the front with a clean
attempt count, however old it is; one past the give-up age gets a single try. Nothing here can affect ingest, transcription or playback: the queue row is written
in the same transaction as the work that caused it and drained by a separate worker job, so a
receiver that is down costs keyup a retry and nothing else. Delivered rows are receipts and the
nightly pass drops them after a week; `failed` and `pending` ones are never pruned by age, because a
parked delivery is exactly the one somebody comes back to retry.

## Mapping agencies and units

An outside system usually names an agency and a unit, not a talkgroup. Talkgroups carry
`agency_code` and radios carry `unit_id` and `agency_code`; `GET /api/agencies` lists the agencies
with the talkgroups and radios mapped to each, and `?agency=` / `?unit=` work on every call filter.
See [TALKGROUPS.md](TALKGROUPS.md) for loading an agency list (`keyup seed-agencies`), classifying
talkgroups from a rules file (`keyup classify-talkgroups --rules`), and flagging the shared dispatch
channels no single agency owns (`keyup mark-shared`).
