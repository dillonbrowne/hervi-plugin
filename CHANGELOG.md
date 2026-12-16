# Changelog

## 0.5.0 (2026-12-15)

For Hermes `>=1.0.4,<1.1`, tested on 1.0.4 with a simulated mobile client. **The current App Store app uses a
different protocol.** Keep [v0.4.2](https://github.com/dillonbrowne/hervi-plugin/tree/v0.4.2) for that app and
Hermes 0.22.5 or 0.23.x. See [compatibility and installation](https://github.com/dillonbrowne/hervi-plugin#install).

- Replaced the custom gateway request and private session lookups with `ctx.request_client`, public session helpers
  and the built-in `plugin.request` envelope. No changes to Hermes's request table.
- Phone tools are off by default. A compatible client must be present on the calling turn. Requests are live only:
  no reconnect replay, offline phone-card alerts or retries after disconnect.
- Replaced the dashboard push routes with six session-authorized `ctx.register_rpc` methods. Health and push remain
  separate opt-ins. The status command reports the public API and required client protocol.

## 0.4.2 (2026-12-12)

First standalone release of the Hervi plugin for Hermes, under the MIT License. Supports Hermes 0.22.5 and 0.23.x.

- Ask before using Reminders, Calendar, Weather or approximate location on iPhone.
- Choose whether to enable read-only Apple Health requests and notifications when Hervi is closed.
- Install per profile using the [setup instructions](https://github.com/dillonbrowne/hervi-plugin#install).
- `push_relay` now defaults to `https://relay.hervi.app` (the contract's `default_relay`), on Hervi's own domain.
  The old default, `https://hervi-push.dbee.me`, is the same relay and keeps answering, so a home with the old
  plugin, or with `push_relay` set to the old address, keeps sending. `hermes hervi status` names the new host.
- A home that allows only certain outbound names must allow `relay.hervi.app`.

## 0.4.1 (included in 0.4.2)

Files in Hervi chats. Still Hermes 0.22.5 and 0.23.x; no contract change.

- A second system-prompt section, `hervi.files`, in every Hervi chat (whether or not the phone tools are on): to
  show the person a file, write `MEDIA:/absolute/path` on its own line; a full path outside code formatting shows
  the same way, so mention a file without showing it by its name. Hermes gives the model no file-delivery hint for
  Hervi chats, so it guessed, and a path in code formatting never reached the phone. New chats get it.

## 0.4.0 (included in 0.4.2)

Apple Health, read on request: thirteen more tools in the `hervi_phone` toolset (the phone tools contract stays
schema version 1). Still Hermes 0.22.5 and 0.23.x.

- New setting `plugins.entries.hervi.settings.health` (default off; true, "true", "on", "yes" or 1, as `push`
  reads). While it is off the 13 `hervi_health_*` tools are hidden from the model (their `check_fn`), the system
  prompt names none of them, and a call that still arrives gets `health_not_offered` without asking the phone.
- While it is on, the system prompt gains a short Apple Health paragraph (the shortest span, empty is not zero, no
  diagnosis, no saving to memory unless asked).
- `hermes hervi status` has an `Apple Health` row, and `--json` a `health: {on, why}` fact.
- Logs name a Health call by its family (`phone tool health call`), never by the area asked about; no values, as
  before.
- Compatibility: older Hervi apps can't read Health (the model hears `not_delivered`). Turn it on only for a profile
  one person uses.

## 0.3.0 (included in 0.4.2)

Relay passes: the push relay sends only to device tokens that a genuine Hervi app proved with Apple's App Attest.
Nothing to set up. Push contract still version 1 (`contract/push.json` gains the routes and the `pass_needed`
outcome, not a new schema). Still Hermes 0.22.5 and 0.23.x.

- Three dashboard routes forward the phone's calls to the relay and return its answer: `POST
  /api/plugins/hervi/push/challenge`, `/push/attest` and `/push/renew`, ids in the body only, at most 16 KiB
  (16384 bytes; 16385 is refused), behind the same admission as the other routes. The plugin never reads or keeps
  what passes through.
- Each phone's pass is stored with its registration (`pass`, dropped with the token if the token changes). The
  `register` and `status` answers carry `pass` for that phone, and every notify sends it.
- When the relay answers `pass_needed`, the phone's pass is marked refused until it brings a new one; the phone
  renews it the next time Hervi opens.
- `hermes hervi status` has a `Passes` row (`2 ok, 1 missing`, or a dash with no phones) and, in `--json`,
  `push.phones_passes: {ok, missing, expired, refused}`: counts only. A note appears when a phone's pass is expired
  or refused.
- Compatibility: Hervi 1.2 and 1.3 keep working (the contract's schema stays 1). Hervi 1.4 attests only with this
  plugin. The relay will require passes later: once it does, a household still on 0.2.0 stops getting notifications
  until it updates.
- Nothing is logged that identifies a phone or a pass: no pass, challenge, attestation, assertion or key id.

## 0.2.0 (included in 0.4.2)

Push notifications when the Hervi app is closed (opt-in), for the push contract, version 1
(`contract/push.json`). Still Hermes 0.22.5 and 0.23.x.

- Two new settings: `plugins.entries.hervi.settings.push` (the household's switch, off by default; true, "true",
  "on" or 1 turn it on) and `push_relay` (default `https://hervi-push.dbee.me`; https only, or http to this
  computer for tests). Both are read when needed, in the dashboard and in a profile's plugin host.
- Hooks `on_session_end` (a reply: the turn completed and wasn't interrupted or failed) and
  `on_human_input_request` (an approval, or a quick question; never a password prompt), plus an approval before
  every phone-tool card. Only for a Hervi chat on the dashboard, from its top-level agent, with no app attached
  (`_session_answering_clients` empty), the switch on and a phone registered. The hooks only queue.
- One background worker per loaded copy of the plugin sends to the relay's `/v1/notify`: urllib, no redirects,
  5 s per try and one retry after 2 s on a 5xx or a network error, a queue of 64 (more are dropped and counted),
  at most one push per phone, chat and kind every 15 s. Only `{token, environment, kind, tag, rid, ttl_s}` leaves
  home; the tag and rid are HMACs under the phone's key. `gone` removes the phone; a corrected environment is
  stored.
- Dashboard routes (`dashboard/manifest.json`, a hidden tab, and `dashboard/plugin_api.py`):
  `POST /api/plugins/hervi/push/status`, `/push/register`, `/push/unregister`, ids in the body only, at most
  2048 bytes, behind the dashboard's sensitive-route admission. They work in the dashboard and in a profile's plugin
  host child. Restart `hermes serve` after `plugins update`: a plugin host keeps the routes it loaded.
- Registrations in the profile's plugin state (`PluginState("hervi")`, `push_devices`): at most 5 phones (the
  least recently refreshed goes), dropped after 30 days without a refresh.
- `hermes hervi status` reports push (the switch, the relay's host, the phones, the last push, and notes) in text
  and `--json`; `hermes hervi push test` sends the test notification to every phone and prints each outcome.
- The log records the kind, the outcome, the time taken and counts: never a token, key, tag, rid, device id,
  chat id or the relay's address.
- `plugin.yaml` declares `provides_hooks` and the two settings in `config_schema`.

## 0.1.0 (included in 0.4.2)

The first release, for Hermes 0.22.5 and 0.23.x (`requires_hermes: ">=0.22.5,<0.24"`) and the phone tools contract,
version 1.

- Seven tools in the `hervi_phone` toolset, each forwarded to the Hervi app as one `hervi.phone_tool` server
  request: `hervi_reminders_add`, `hervi_reminders_list`, `hervi_reminders_complete`, `hervi_calendar_list`,
  `hervi_calendar_add`, `hervi_weather_get`, `hervi_location_get`.
- Only in Hervi chats on the dashboard (`hermes serve`); everywhere else, and under `dashboard.turn_isolation` or
  `plugins.isolation: host`, a call is refused before anything is sent.
- Arguments are checked against the contract (real calendar dates included) before they reach the phone.
- The model gets the phone's answer, trimmed to the contract's result shapes, or a fixed message for each outcome:
  declined, no answer by the deadline, not delivered, permission off, and the rest of `model_results`.
- Waits 300 s by default (`plugins.entries.hervi.settings.timeout_s`, 10 to 300, and 30 s under Hermes's tool-call
  limit).
- A system-prompt section for Hervi chats only, at most 4000 characters.
- `hermes -p <profile> hervi status` (and `--json`).
- One log line per call, with argument names and never values.
- Every Hermes internal it uses is in `bridge.py` and probed when the plugin loads.
