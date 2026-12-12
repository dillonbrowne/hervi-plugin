# Hervi plugin for Hermes

[Hervi](https://www.hervi.app/) is a private iPhone chat app built for
[Hermes Agent](https://github.com/NousResearch/hermes-agent). This optional plugin adds phone tools and
notifications. You can already chat, share photos, review approvals and join by invite without it.

With the plugin, Hermes can ask your iPhone to:

- add, list and check off **reminders** (they go into the iPhone’s Reminders app, and iOS reminds them);
- list and add **calendar** events;
- get the **weather** from Apple Weather, where the phone is or for a named place;
- find **roughly where the phone is** (the town, never an exact spot);
- read **Apple Health** data, when the household turns it on: see [Apple Health (optional)](#apple-health-optional).

**Nothing happens without the person.** Every call, reads included, shows a card in the Hervi app with **Allow**
and **Not now**. The phone does the work only after Allow, asking iOS for permission the first time. Everything
Apple runs on the phone with the app’s own permissions: the home computer needs no Apple account and no Mac, and
the plugin is plain Python (standard library only).

**What goes to the home computer** (and to the AI model it uses, like anything typed in a chat): titles, times,
lists, calendar names, event locations, the weather, and the town. Never coordinates, and never the notes,
attendees or links of events and reminders.

It can also **notify the phone when Hervi is closed** (a reply is ready, the assistant needs an OK, or it has a
quick question). That’s off until the admin and the person both turn it on: see
[Push notifications (optional)](#push-notifications-optional).

## How it works

1. The model calls a tool, say `hervi_reminders_add {title, day, time}`.
2. The plugin checks the chat came from the Hervi app on the dashboard (`hermes serve`) and that the arguments fit
   the bundled contract (`contract/phone-tools.json`), then sends the server request
   `hervi.phone_tool` to the Hervi app attached to the chat and waits (5 minutes at most).
3. The app shows the card. A phone that’s in someone’s pocket gets the card when the app opens again, with the
   time that’s left.
4. The app answers with `request.answer`, and the plugin gives the model a short JSON result: the phone’s answer, or
   a fixed message (`declined`, `no_answer`, `not_delivered`, `permission_off`, …) that says nothing was done.

The tools: `hervi_reminders_add`, `hervi_reminders_list`, `hervi_reminders_complete`, `hervi_calendar_list`,
`hervi_calendar_add`, `hervi_weather_get`, `hervi_location_get` (toolset `hervi_phone`), plus the 13 `hervi_health_*` tools while the `health` setting is on.

Every Hervi chat also gets a short note in its system prompt on showing files: write `MEDIA:/absolute/path` on its own
line (a full path outside code formatting works too). Hermes has no such hint for Hervi chats, so without the plugin
the model guesses. Like the rest of the prompt, it's frozen into each chat, so it shows in new chats.

## Requirements and limits

- **Hermes 0.22.5 or 0.23.x** (`requires_hermes: ">=0.22.5,<0.24"`), on Linux or macOS, in Docker or Kubernetes.
  Each new Hermes release needs a plugin release: the plugin relies on Hermes internals (`bridge.py`; see
  “Why internals”), and on a Hermes outside the range Hermes doesn’t load it.
- **Hervi chats through `hermes serve` only.** Chats from Hermes Desktop, the dashboard’s web chat, the
  command line, messaging apps or cron get “Phone tools work only in chats from the Hervi iPhone app.” So do two
  setups that run chats away from the phone’s connection: `dashboard.turn_isolation: true` and
  `plugins.isolation: host`. Leave them at their defaults: `turn_isolation: false`, and on 0.23 `plugins.isolation:
  in_process` (its other value is `host`; 0.22.5 has no such setting).
- **A Hervi build with phone tools** on the phone. An older build can’t take the request (the model hears
  `not_delivered`).

## Install

Install it **per profile** on the computer running Hermes. Use the dashboard’s Hermes home and lock directory.
Replace `family-anna` with the profile name. See the [setup guide](https://www.hervi.app/docs/getting-started/)
if you’re setting up Hermes for the first time.

```sh
hermes -p family-anna plugins install https://github.com/dillonbrowne/hervi-plugin --no-enable
hermes -p family-anna plugins enable hervi
hermes -p family-anna hervi status
```

- The plugin is at the repository root. Hermes installs it as `profiles/<profile>/plugins/hervi`.
- `--ref <40-character commit>` pins one commit. `hermes -p <profile> plugins update hervi` updates it later.
- **Install, then enable**, rather than `install --enable`: `plugins enable` also adds `hervi_phone` to the
  profile’s saved `platform_toolsets.cli` list (keeping the file’s comments); `install --enable` doesn’t.
- **These commands start no gateway** (checked on 0.22.5, 0.23.0 and 0.23.1: no gateway process, pid file, socket or
  lock afterwards). `plugins install` and `plugins enable` only *ask* a gateway or dashboard that’s already running
  to load the plugin. They do write the profile: its `config.yaml` (`plugins.enabled`, and `_config_version` if it
  had none), and the folders and default `SOUL.md` Hermes gives any profile that lacks them. Run nothing else
  against Hervi’s home: not the chat (`hermes` alone), `hermes gateway` or `hermes sessions adopt`.
- On a home the Hermes command line hasn’t run in before, Hermes may first prepare its dependency environment there
  (`$HERMES_HOME/installs`, a few hundred MB, once).

### Without the Hermes command line

Download and extract the [release](https://github.com/dillonbrowne/hervi-plugin/releases/latest). From the
extracted folder, copy the plugin into the profile and edit its config yourself. `HERMES_HOME` below is the
dashboard’s home directory.

```sh
mkdir -p "$HERMES_HOME/profiles/family-anna/plugins/hervi"
cp -R *.py plugin.yaml contract dashboard LICENSE "$HERMES_HOME/profiles/family-anna/plugins/hervi/"
```

The folder must be named `hervi`. Then add the config lines below and restart the dashboard. To update a copy,
move the old folder out of `plugins` before copying the new files so obsolete files don’t remain.

### Docker

Run the commands inside the container, with the image’s own `hermes` and its home (`/opt/data` in Hermes’s image):

```sh
docker exec -it <container> hermes -p family-anna plugins install https://github.com/dillonbrowne/hervi-plugin --no-enable
docker exec -it <container> hermes -p family-anna plugins enable hervi
docker restart <container>
```

Or copy the extracted release into the data volume. Run these commands from the extracted folder after moving
any old `hervi` plugin out of the way:

```sh
docker exec <container> mkdir -p /opt/data/profiles/family-anna/plugins/hervi
docker cp ./. <container>:/opt/data/profiles/family-anna/plugins/hervi
```

then edit the profile’s `config.yaml`.

### Kubernetes

The profile lives on the volume. In a pod with more than one container, name Hermes’s container in every
`kubectl exec` and `kubectl cp` (`-c <container>`): `HERMES_HOME` is set per container. Pick one way:

- **Bake it in (best for a locked-down cluster).** Ship a pinned release in your image or a ConfigMap,
  and have an init container replace `$HERMES_HOME/plugins/hervi` (or `profiles/<profile>/plugins/hervi`) with it
  on every start. Then a new pod always runs the version you tested.
  - Ship `*.py`, `plugin.yaml`, `LICENSE`, `contract/` and `dashboard/`, including the files in
    files in three subfolders (`contract/phone-tools.json`, `contract/push.json`, `dashboard/manifest.json`,
    `dashboard/plugin_api.py` and `dashboard/dist/index.js`). A ConfigMap's keys are flat, so map those files with
    `items` paths.
  - The plugin keeps no state in its folder. At run time only Python writes `__pycache__` there, and losing it at
    a restart is harmless. Push registrations live in the profile’s plugin state (`plugin-data/`, on the volume).
  - Turn it on in the profile’s config with `plugins.enabled: [hervi]`, and see the toolset note below.
  - Write that setting **before Hermes starts**, from the init container. If it’s applied as the containers start
    (`hermes config set` in a start script), the dashboard can look for plugins before the setting is saved: the first
    rollout then needs one more restart.
  - `plugins list` shows `provenance: manual` for a plugin copied into place. That’s expected for a baked-in or
    copied install.
  - On a profile with no saved toolset list, `hervi status` says `Toolset default (on by default …)`. That’s fine.
    Don’t save a list just for this: a saved list also freezes every other toolset.
- **Copy it in:** `kubectl exec -n <namespace> <pod> -- mkdir -p /opt/data/profiles/family-anna/plugins`, then
  `kubectl cp <extracted-folder> <namespace>/<pod>:/opt/data/profiles/family-anna/plugins/hervi`. The container needs `tar`. To
  update, delete the old `hervi` folder there first. Then edit the profile’s `config.yaml` and restart the pod. A copy
  lasts as long as the volume, outside whatever manages the pod.
- **Install in the pod:** `kubectl exec -it <pod> -- hermes -p family-anna plugins install https://github.com/dillonbrowne/hervi-plugin --no-enable`,
  then `... plugins enable hervi`. This needs `git` in the pod and HTTPS access to GitHub. A pod whose network policy blocks
  the git host can’t do this: bake it in or copy it.

## The family profile’s config

Add to `profiles/<profile>/config.yaml`:

```yaml
plugins:
  enabled: [hervi]
platform_toolsets:
  cli: [clarify, memory, session_search, todo, hervi_phone]   # layer 1 plus the phone tools
```

- **Dashboard chats take their tools from `platform_toolsets.cli`**, whatever app started them, so `hervi_phone`
  goes there. A plugin’s toolset is on by default when that list leaves it out, but only until something saves the
  list again; list it.
- **Never put `hervi_phone` in `agent.disabled_toolsets`.** That list wins over everything.
- The tools wait behind Hermes’s tool search (`tool_search`, `tool_call`) like every plugin tool; the plugin’s
  prompt tells the model so.
- Optional: how long the plugin waits for the person, in seconds (10 to 300, default 300):

  ```yaml
  plugins:
    entries:
      hervi:
        settings:
          timeout_s: 300
  ```

  It also stays 30 s under Hermes’s limit for one tool call (`timeouts.tools.sequential_call`, 420 s by default).
- Enabling the plugin in the home’s `default` profile as well lets Hervi see it sooner: Hermes loads the launch
  profile’s plugins when the dashboard starts, and another profile’s only when that profile’s first chat starts.

## Restart, then start a new chat

Restart the dashboard (`hermes serve`). Then start a
**new chat** in Hervi: a chat keeps the tools and instructions it started with. In Hervi, Settings › Phone tools
shows “Ready” once the home computer has the plugin.

## Check it: `hervi status`

```sh
hermes -p family-anna hervi status          # add --json for scripts
```

It prints the plugin, contract and Hermes versions, whether the Hermes internals it needs are there, the profile’s
plugin and toolset settings, the isolation modes that would break it, the wait it uses, and push (below). It prints
no secrets and changes nothing. Exit status 0 means nothing blocks phone tools for that profile (push only adds
notes).

From the repository root, `hermes plugins validate . --json` should pass every check, with one warning: “private core imports”, all in
`bridge.py` (0.23 adds a second, “private core attribute access”, also in `bridge.py`). It builds a test runtime
in the Hermes home it runs with, so give it a throwaway `HERMES_HOME`.

## Apple Health (optional)

Off by default. With the `health` setting on, the assistant can ask the person's iPhone to read their Apple Health
data, one area at a time, through 13 more tools: `hervi_health_activity`, `hervi_health_sleep`,
`hervi_health_heart`, `hervi_health_body`, `hervi_health_workouts`, `hervi_health_mindfulness`,
`hervi_health_nutrition`, `hervi_health_mobility` and, for what many people keep private, `hervi_health_cycle`,
`hervi_health_mood`, `hervi_health_medications`, `hervi_health_symptoms` and `hervi_health_alcohol`. They read only;
nothing is ever written to Health.

```yaml
plugins:
  entries:
    hervi:
      settings:
        health: true      # true, "true", "on", "yes" or 1; anything else (or leaving it out) is off
```

- **Two switches, and a card each time.** The admin's `health` setting makes the tools exist; the person also turns
  Health on in the Hervi app (Settings, Phone tools), and keeps cycle tracking, moods, medications, symptoms and
  alcohol off until they choose otherwise. Every read still shows a card with Allow and Not now.
- **While the setting is off** the tools are hidden from the model, the system prompt doesn't mention them, and a
  call that arrives anyway gets `health_not_offered` without the phone being asked. Hermes caches a tool's
  availability for about 30 seconds and tolerates a flaky check for 60 more, so turning the setting off can leave the
  tools listed for up to about 90 seconds (the handler still refuses); the prompt is frozen into each chat when it
  starts, so a change shows in new chats.
- **One person per profile.** Health data is personal, so turn this on only for a profile one person uses. The
  note under Troubleshooting applies: two phones on one profile both get the card, and both could answer.
- **What leaves the phone**: only the numbers and entries the person allowed for that request (a span of days or
  weeks, never a whole history), in the answer for the assistant. They reach the AI model like anything typed in a
  chat, and stay in that chat's history on the home computer. Never anything written back to Health.
- **Logs name the family, not the area.** The plugin's log line for a Health call says `phone tool health call`,
  with the argument names, an outcome and the wait. Never the tool's name (it names the area asked about), a value,
  a result or the phone's clock.
- **Memory.** The assistant is told not to save Health numbers to its memory unless the person asks. That is an
  instruction, not a lock: a profile that shouldn't remember them should not have the `memory` toolset.
- `hermes hervi status` has an `Apple Health` row (`on (...)` or `off (...)`, with the setting's state).

## Push notifications (optional)

The plugin can tell the person’s iPhone when something happens in a Hervi chat while the app is closed:

- **a reply is ready** (a turn finished, not stopped or failed);
- **the assistant needs their OK** (an approval, or a phone-tool card; iOS shows it as time-sensitive);
- **it has a quick question**.

The phone shows the assistant’s name, the chat’s title and a fixed line (“Your answer is ready.”), just as Hervi’s
own notes look, and a tap opens the chat. While the app is attached to the chat (open, or for its few seconds in the
background) the app shows its own notes and the plugin sends nothing. Failures, stops and cron results never notify.
Like phone tools, it works for Hervi chats through `hermes serve` with in-process turns
(`dashboard.turn_isolation` off).

**What leaves the home computer.** Only what `contract/push.json` lets through: the phone’s notification token
(Apple’s), whether it’s a development or App Store build, the kind (`reply`, `approval`, `question`, `test`), two
opaque tags (keyed hashes that only the phone can turn back into the chat and its registration) and the timing.
Never a chat’s text, title or id, a name, the profile’s name or an address. They go to the **push relay**, by
default `https://relay.hervi.app`: a small service that holds the app’s Apple key, keeps nothing and logs
nothing, and sends Apple only the kind’s fixed text. The home computer needs outbound HTTPS to it; the phone never
talks to it. Before plugin 0.4.2 the default was `https://hervi-push.dbee.me`, the same relay, which still answers.

**Two opt-ins.** Nothing registers or sends until both are on.

1. **The admin turns on `push` for the profile** (off by default, because it uses the relay). Each profile has its
   own switch. In `profiles/<profile>/config.yaml`:

   ```yaml
   plugins:
     entries:
       hervi:
         settings:
           push: true
           # push_relay: https://relay.hervi.app   # the default; https only
   ```

   (or `hermes -p family-anna config set plugins.entries.hervi.settings.push true`). The plugin reads it each time,
   so it needs no restart. `push_relay` must be `https://` (plain `http://` only to this computer, for tests); with
   any other address, nothing is sent and `hervi status` says why.
2. **The person turns on Settings › Notifications › Even when Hervi is closed** in the app. The app registers the
   phone through the plugin’s routes, with its usual sign-in. A profile keeps at most 5 phones (the one refreshed
   longest ago goes first); a phone is dropped after 30 days without a refresh, when Apple says its token is gone,
   or when the person signs out.

**The routes.** The plugin adds six dashboard routes and no page (`dashboard/manifest.json` has a hidden tab):
`POST /api/plugins/hervi/push/status`, `/push/register` and `/push/unregister`, every id in the body, and
`/push/challenge`, `/push/attest` and `/push/renew`, which forward the phone's App Attest calls to the relay (the
phone never talks to the relay itself; the body goes unchanged, up to 16384 bytes for attest and renew) and always
answer HTTP 200 `{status, challenge|pass}` with `status` ok, rejected, throttled, failed, `off` (push is off or the
relay's address can't be used; the relay isn't called) or `unreachable`. The status answers carry `pass` (`ok`,
`missing`, `expired` or `refused`) for the asking phone. Hermes serves
them in the dashboard for the launch profile and in the profile’s plugin host for the others; both apply the
dashboard’s sign-in and its check for sensitive routes. A profile without the plugin answers `404 Plugin not found`,
which Hervi shows as “not on the home computer”. Registrations live in the profile’s plugin state
(`plugin-data/…/state.json`).

**Restart `hermes serve` after `plugins update`.** A profile’s plugin host keeps the routes it first loaded until
the dashboard restarts.

**Check it.**

```sh
hermes -p family-anna hervi status      # Push (on/off), Relay (its host), Phones, Passes, Last push, and notes
hermes -p family-anna hervi push test   # “Notifications are working.” to every registered phone, now
```

`push test` prints the relay’s answer for each phone, in the order they registered, such as
`2 phones: sent, gone (relay relay.hervi.app)`. A phone that’s gone was removed and registers again the next time
Hervi opens. Exit status 0 means every phone’s was sent.

**Relay passes.** Once the relay requires passes, it sends only to phones that proved they are the real Hervi app on a real iPhone, so
nobody else can send notifications through it. There is nothing to set up: the phone gets a pass from the relay
when it registers (Hervi 1.4 and later), and the plugin keeps it with the phone and sends it with each
notification. The plugin only forwards the phone’s three requests (`/push/challenge`, `/push/attest` and
`/push/renew`, up to 16 KiB each) and never reads them. `hervi status` shows a **Passes** row that counts the
phones by state, never the passes themselves: `ok`, `missing` (no pass yet: a phone with an older Hervi, or a Hervi 1.4 phone whose attestation failed),
`expired` or `refused` (the relay turned it down). A phone with an expired or refused pass renews it the next time
it opens Hervi. A household still on plugin 0.2.0 stops getting notifications once the relay starts requiring
passes, so update the plugin with the rest.

**How it sends.** The hooks only queue: one background thread per loaded copy of the plugin sends one notification
at a time (5 s per try, one retry after 2 s on a server or network error, no redirects, at most 64 waiting; more are
dropped and logged). The same phone gets at most one notification per chat and kind every 15 s. If the relay can’t
be reached, that notification is skipped; Hervi still shows everything when it opens.

**Logs.** One line per notification, starting `Hervi push`: the kind, the outcome, the time taken and counts
(`Hervi push reply: sent after 0.3 s (1 attempt)`), and one per route request (`Hervi push route register: 200
after 0.01 s`). Never a token, key, tag, device id, chat id or the relay’s address. At start-up, each process that
loads the plugin logs `Hervi push: 2 of 2 hooks registered (push is off in this profile)` or `(… on …)`. That is the
switch at that moment, not a warning: the hooks and the routes read it again on every event, so turning `push` on
later needs no restart. The warning that means nothing will be sent starts `Hervi push is off:`.

## Troubleshooting

| What you see | Why | What to do |
|---|---|---|
| “'hervi' is not a `hermes` command” | The plugin isn’t installed or enabled in that profile (`-p`). | Install and enable it for that profile. |
| The dashboard log says “Hervi phone tools are off: this Hermes (…) lacks …” | This Hermes changed an internal the plugin uses. | Update the plugin; until then the assistant has no phone tools. |
| Hermes skips the plugin: “requires hermes >=0.22.5,<0.24” | A Hermes release the plugin isn’t certified for. | Update the plugin, or stay on a supported Hermes. |
| Hervi says the home computer doesn’t have phone tools yet | The dashboard hasn’t loaded the plugin: not restarted, not enabled for that profile, or no chat in that profile since the restart. | Restart, open a chat once (or enable it in `default` too), then look again. |
| The assistant never offers phone tools | The toolset is off for the profile, or the chat is older than the plugin. | `hervi status`, then a new chat. |
| “Phone tools work only in chats from the Hervi iPhone app” | The chat came from another app, or `turn_isolation` / `isolation: host` is on. | Use Hervi; turn those modes off (`hervi status` names them). |
| “The Hervi app didn’t take the request” | Something answered before the phone could: another app with the chat open (below), a Hervi build without phone tools, or the chat was stopped. | Close the chat in other apps; update Hervi. |
| “Nobody answered on the phone in time” | No one tapped Allow or Not now within the wait. | Nothing to fix; ask again. |
| “Hervi isn’t allowed to use this on the iPhone” | The iOS permission is off. | iPhone Settings › Hervi. |
| Hervi says notifications aren’t turned on at home | `push` is off for that profile. | Turn it on (Push notifications, above). |
| No notification arrives when Hervi is closed | The person hasn’t turned on “Even when Hervi is closed”, the relay can’t be reached, or Hervi was still attached to the chat. | `hervi status` (Phones, Last push), then `hervi push test`. |
| `hervi status` says “Passes: 1 refused” (or expired), with a note about renewing | The relay turned down that phone’s pass, or it ran out. | Nothing on this computer: that phone opens Hervi once and renews it. |
| `hervi status` says “Passes: … missing”, with phones registered | Those phones have no pass yet: they run a Hervi older than 1.4, or a 1.4 phone couldn’t attest (its Settings says why). | Update Hervi on older phones; on a 1.4 phone, open Hervi and see Settings › Notifications. (“Passes: —” appears only when no phones are registered.) |
| The dashboard log says “Hervi push is off: …” | This Hermes lacks an internal push needs, or `push_relay` isn’t https. | Update the plugin, or fix `push_relay`. |
| Notifications stopped after `plugins update` | The profile’s plugin host still runs the old routes. | Restart `hermes serve`. |

**Logs.** Each call writes one line to the dashboard’s log, starting `Hervi phone tool`: the tool, the first 8
characters of the call id, the first 4 of the chat id, the outcome, the time waited, and the argument *names*. Never
an argument value, a result or the phone’s clock.

### The Desktop and web-tab hazard

If **Hermes Desktop or the dashboard’s web chat** has the same chat open, it answers the phone request at once with
“unknown method” (it has no handler for it), and Hermes settles the request before the phone can: the model hears
`not_delivered`, and the card on the phone goes away when the turn ends. If someone taps Allow in that gap, the
phone does it and shows that the assistant had stopped waiting. Keep Hervi’s chats in Hervi.

Two phones on one profile both get the card; the first answer counts. If both tap Allow on a write, it can happen
twice. Give each person their own profile.

## Why internals

Hermes has no plugin API yet for asking the connected app something. `bridge.py` is the only module that touches
Hermes internals, all of them unchanged in 0.22.5, 0.23.0 and 0.23.1, and it checks them when the plugin loads (if
one is missing, the plugin registers no tools):

- `tui_gateway.contracts.registry.server_request` declares `hervi.phone_tool` at runtime, which also makes it show
  in `client.capabilities`, so Hervi can tell the plugin is there;
- `gateway.session_context.get_session_env("HERMES_UI_SESSION_ID")` and `tui_gateway.server._sessions` find the
  chat and its source;
- `tui_gateway.server_requests.send` sends the request and waits; a phone that reconnects gets it back from
  `open_requests`;
- `agent.tool_executor` / `agent.deadline` give Hermes’s tool-call limit;
- for push: the chat’s top-level agent in `tui_gateway.server._sessions` (to leave out sub-agents, and for the
  chat’s lineage root), `_session_answering_clients` (whether an app is attached), `hermes_cli.plugins_state.PluginState`
  (the registrations) and `hermes_cli.plugin_host_http_auth.admitted_for_sensitive_route` (the routes’ guard). If
  one of the first is missing, the plugin sends no notifications; without the guard, the routes refuse every
  request.

## Development

Run from the root of a GitHub checkout with Python 3.11 or later. The unit tests use only the standard library.
Two tests compare the bundled contracts to their upstream copies and skip in a standalone checkout.

```sh
python3 -I -B -m unittest discover -s tests -t .
tests/integration/run.sh --python /path/to/hermes/venv/bin/python --hermes-src /path/to/hermes-agent
```

The integration run loads the plugin through Hermes’s own discovery, drives real server requests (Allow, Not now,
an error reply, a timeout, a phone that reconnects), mounts the push routes with the dashboard’s own code and in a
real plugin host child, fires the push hooks through Hermes’s own dispatch to a loopback fake relay
(`tests/fake_relay.py`), then installs it with `plugins install file://…#plugin`, enables it, and runs
`hervi status`, `hervi push test` and `plugins validate`, checking that no gateway is left behind. `--no-cli` skips
the command-line part.

The plugin reads the tool and push definitions from `contract/phone-tools.json` and `contract/push.json`.
This repository receives versioned snapshots. Please report problems in
[Issues](https://github.com/dillonbrowne/hervi-plugin/issues) without including messages, private data or credentials.

## License

The Hervi plugin for Hermes is available under the [MIT License](LICENSE).
