# Hervi plugin for Hermes

[Hervi](https://www.hervi.app/) is an iPhone chat app for [Hermes Agent](https://github.com/NousResearch/hermes-agent).
This optional plugin lets Hermes ask a phone to add a reminder, check a calendar, get the weather or share an
approximate location. The phone must ask for approval every time, including reads. Apple Health reads and push
notifications are separate opt-ins.

**Using [Hervi from the App Store](https://apps.apple.com/us/app/hervi/id6833560433)? Use plugin
[v0.4.2](https://github.com/dillonbrowne/hervi-plugin/tree/v0.4.2) and the
[iPhone setup guide](https://www.hervi.app/docs/getting-started/).** The current app speaks the standalone
dashboard protocol. It cannot answer the Hermes 1.x `plugin.request` message or use the new push RPCs.

| Plugin | Hermes on Linux or macOS | Client |
| --- | --- | --- |
| [0.4.2](https://github.com/dillonbrowne/hervi-plugin/tree/v0.4.2) | 0.22.5 or 0.23.x, standalone `hermes serve` | Current iPhone app |
| 0.5.0 | `>=1.0.4,<1.1`, in-process gateway plugins | A Hervi mobile client implementing the protocol below. Tested on 1.0.4 with a simulated client. |

## Install

Use one profile per person. Replace `family-anna` with the name of an existing profile.

**For the current iPhone app**, keep the full `--ref` to install the compatible release:

```sh
hermes -p family-anna plugins install https://github.com/dillonbrowne/hervi-plugin --ref 5f468f83d2f69c7637590adcc8e27966468f54fc --no-enable
hermes -p family-anna plugins enable hervi
hermes -p family-anna hervi status
```

Restart `hermes serve` and start a new chat. The [0.4.2 guide](https://github.com/dillonbrowne/hervi-plugin/blob/v0.4.2/README.md)
covers Docker, Kubernetes, settings and troubleshooting for that release.

**For the 1.x gateway**, use a separate profile with a compatible test client:

```sh
hermes -p family-anna plugins install https://github.com/dillonbrowne/hervi-plugin --no-enable
hermes -p family-anna plugins enable hervi
hermes -p family-anna hervi status
```

`status` checks the local profile and public plugin API. It cannot check whether the phone supports this protocol.
Use `status --json` for the same facts without chat content, tokens or keys. The plugin adds no Python dependencies.

### Enable phone tools on Hermes 1.x

Leave `phone_tools` off unless you have a client that handles the protocol below. Merge these settings into the
profile’s `config.yaml`, keeping your existing entries. Restart the gateway and open a new chat.

```yaml
plugins:
  enabled: [hervi]
  entries:
    hervi:
      settings:
        phone_tools: true
        timeout_s: 300
        health: false
        push: false
```

Keep `hervi_phone` in `platform_toolsets.cli` if you use a saved toolset list, and out of `agent.disabled_toolsets`.
Use in-process plugins. A hosted plugin has no local session creator to check. Legacy isolated dashboard turns
cannot reach a gateway viewer. If the public request or session APIs are missing, no phone tools or hooks load.

The plugin registers 20 tools. Seven cover Reminders (add, list, complete), Calendar (list, add), weather and
approximate location. The other 13 are read-only Apple Health tools. Hermes can cache tool availability by profile;
the handler checks the profile switches and the actual turn again before every call. The `hervi.files` prompt
explains file display in Hervi chats. The `hervi.phone` section describes only enabled tools.

### Client protocol

1. Connect to the authenticated Hermes gateway. Send `client: {"name":"hervi","kind":"mobile"}` in both
   `client.capabilities` and `session.create`, with `source: "gui"` on creation. Use a dedicated profile. Client
   labels select a protocol; they do not authenticate a person or identify a physical device.
2. The plugin checks the session creator, submitting client, turn origin, delegation, forks and viewers using
   [`hermes_cli.plugin_session`](https://hermesagent.com/docs/user-guide/features/plugins).
   It requires one matching viewer at dispatch. It reads the local conversation ID with the public
   `gateway.session_context.get_session_env` helper, never from model arguments.
3. The handler calls `ctx.request_client(session_id, "phone_tool", payload, timeout=...)`. Hermes routes
   `plugin.request` with `{session_id, plugin: "hervi", name: "phone_tool", payload}`. The payload is
   `{schema, call_id, tool, arguments, timeout_s, expires_at}` from [the phone contract](contract/phone-tools.json).
   The contract's `hervi.phone_tool` is the legacy method name, not a method added to Hermes.
4. Validate the request, permissions, expiry and call ID on the phone. Show **Allow** and **Not now** before
   doing anything. Never execute a call twice. Return a JSON-RPC result of `{"ok":true,"value":<answer>}` where
   the answer carries the same `call_id` and `schema`, and `status` is `ok`, `declined` or `failed`.
   A person's refusal is a final `declined` answer. The gateway cannot enforce a third-party client's approval UI.
5. Hermes owns viewer selection and timeouts. Requests are session-scoped, not bound to a device. A viewer can
   change between the check and delivery. Only use a profile with trusted clients. Calls wait 10–300 seconds,
   subject to the host's own limits. The plugin never retries or replays a request, including on disconnect.
   Check the phone before repeating a write whose answer was lost.

## Data and permissions

Tool arguments go to a viewer of the chat. Approved answers go back into the conversation on the Hermes host and
to its configured model provider. These can include reminder text, calendar entries, a town, the phone's clock and
time zone, or the requested Health data. The plugin doesn't send chat content or Health results to the push relay.
It runs no shell commands, installs no daemon, and has no telemetry or self-updater.

### Apple Health (optional)

Only enable `health: true` with `phone_tools: true` for one person's profile. A compatible client must also
require the person's opt-in, iOS permissions and approval for each read. No Health writes. Missing values can
mean permission was withheld. The plugin logs the family `health`, not the area or returned values. Hermes's own
chat history, model calls and logging settings still apply.

### Push notifications (optional)

Enable `push: true` only if the person wants notifications and has opted in on the phone. The public
`ctx.register_rpc` methods are `plugin.hervi.push.status`, `.register`, `.unregister`, `.challenge`, `.attest`
and `.renew` (all under `plugin.hervi.push`). Each takes `{session_id, body}` and returns `{code, body}`.
The inner bodies, limits and relay protocol follow [the push contract](contract/push.json). Version 0.5.0 mounts
no dashboard HTTP routes. Hermes checks `session:control` and session authorization; the plugin requires the
host-supplied session ID and validates the body. Any client with this access to the profile can manage its
registrations. The RPCs never return stored device keys or tokens.

The profile's plugin state holds device IDs, APNs tokens and environments, tagging keys, app versions, relay
passes and registration and delivery metadata. A registered device can be removed even when push is off.
`on_session_end` and `on_human_input_request` queue a generic reply, approval or question alert for a Hervi turn
with no viewers. Phone tool cards require a live viewer and do not trigger an offline alert.
`hermes -p family-anna hervi push test` sends a test to each registered phone when push is on.

A bounded worker sends notifications over HTTPS to `push_relay` (default `https://relay.hervi.app`). The relay
receives the token, environment, notification kind, lifetime, two opaque tags and a relay pass when present. It
forwards a fixed notification through Apple Push Notification service. App Attest challenge, attestation and
renewal requests also pass through the plugin to the relay. The relay doesn't receive chat IDs, titles or messages.

## Development

From this repository's root:

```sh
python3 -I -m unittest discover -s tests -t .
hermes plugins validate . --install-deps
tests/integration/run.sh --python /path/to/hermes/venv/bin/python --hermes-src /path/to/hermes-agent
```

The integration suite starts a real gateway in a disposable home, with a loopback model, simulated mobile
viewer and local test relay. It exercises the wire protocol and profile setup, not an iPhone or Apple's services.

## License

The Hervi plugin for Hermes is released under the [MIT License](LICENSE).
