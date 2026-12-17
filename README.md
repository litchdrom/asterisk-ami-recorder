# asterisk-ami-recorder

Records selected Asterisk calls in **stereo (in/out)**, ships them to the
**MANGO OFFICE** offline recognition API and removes the files from disk.

The service talks to Asterisk through **AMI** using
[Panoramisk](https://github.com/gawel/panoramisk). No dialplan change is
required: the recorder uses the AMI **`MixMonitor` action** (Asterisk 11.0.0
and newer) to attach a recorder to a channel that is already running.

```
AMI Newchannel ──► channel matches asterisk.detectionm ──► call session opened
        │
        ├─ Newstate(Up) / Dial(Answer) / Bridge ──► AMI MixMonitor on the channel
        │                                                 (stereo: r()+t() or D)
        ├─ HangupRequest / SoftHangupRequest ──► AMI StopMixMonitor on the
        │                                                 channel (it still lives)
        ├─ Hangup ──► convert to a stereo WAV ──► POST /vpbx/offline_record/recognize
        │                                                 └─► delete the files
        └─ audit.jsonl: start/stop time, direction, described channel (a/b), result
```

## 1. Requirements

| Where | What |
|---|---|
| Asterisk | 11.0.0 or newer, with the `MixMonitor` AMI action (`manager show command MixMonitor` → `[Privilege] system,all`) |
| AMI | a manager user with the **system** or **all** privilege — the `MixMonitor` action requires it — and read access to the events (`read = system,call,all`) |
| MySQL | read access to `asterisk`.`detectionm` (`channel`, `crmid`) and write access to `asterisk`.`detectionm_calls` |
| Python | 3.9+ on the Asterisk host (3.11 recommended) |
| MANGO OFFICE | the "Речевая аналитика / Распознавание разговоров / Офлайн-скоринг" services enabled and an API key + sign |

Both AMI vocabularies are understood: the old `Dial` event with its
`SubEvent` and the `Bridge`/`Link`/`Unlink` events, and the newer
`DialBegin`/`DialState`/`DialEnd` and
`BridgeCreate`/`BridgeEnter`/`BridgeLeave`/`BridgeDestroy` events.

Check the AMI action first:

```console
asterisk -rx "core show version"
asterisk -rx "manager show command MixMonitor"
asterisk -rx "ami show user mango"      # privileges / read / write
```

`manager.conf` (Asterisk 12 and newer — `read` is for the events, `write`
for the actions, `deny`/`permit` are the IP ACL):

```ini
[mango]
secret = <strong password>
read   = system,call,all ; the call events need the "call" privilege
write  = system,all      ; MixMonitor and StopMixMonitor need "system"
; deny   = 0.0.0.0/0.0.0.0
; permit = 127.0.0.1/255.255.255.255
```

Asterisk 11 and older still call the privileges `allow`/`deny`:

```ini
[mango]
secret = <strong password>
allow  = system,all
read   = system,call,all
```

Both `read` lines matter: `Newchannel`, `Dial`, `Bridge` and `Hangup` all
carry `Privilege: call,all`, and Asterisk only delivers an event when the
user may read **every** privilege it lists. With `read = system,all` the
`call` privilege is missing and **no call event arrives at all**. Use
`read = system,call,all` (or simply `read = all`).  `write` needs `system`
for the `MixMonitor` and `StopMixMonitor` actions.

The schema is in [`sql/create_tables.sql`](sql/create_tables.sql):

```console
mysql -u root -p < sql/create_tables.sql
```

## 2. Install

```console
cd /opt/asterisk-ami-recorder
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.yaml config.yaml
cp .env.example .env
chmod 600 .env
$EDITOR .env                              # the secrets
```

Secrets are **not** stored in `config.yaml`. Every value may reference an
environment variable (`${VAR}`) or an environment variable with a fallback
(`${VAR:-default}`), and the variables can come from the environment or from a
**.env file**:

```
MANGO_API_KEY=xxxx
MANGO_API_SALT=yyyy
MYSQL_PASSWORD="a value with spaces"
```

The recorder looks for the `.env` file **next to `config.yaml`** (and then in
the current directory). Another file can be named explicitly:

```console
.venv/bin/python -m mango_recorder --config config.yaml --env-file /etc/recorder.env
```

The rules of the file:

* `KEY=value`, `export KEY=value` and `#` comments are accepted
* the value may be quoted with `"` or `'`, the quotes are removed
* an unquoted value ends at the first `#` that follows a space
* **a variable that is already set in the environment wins** — the file only
  fills the gaps, so a systemd `EnvironmentFile`, a container `env_file` or a
  one-off override still works

`.env` is in `.gitignore`; `.env.example` is the template.

The environment alone works as well, if you prefer it:

```console
export AMI_USERNAME=mango AMI_SECRET=... \
       MYSQL_USER=mango MYSQL_PASSWORD=... \
       MANGO_API_KEY=... MANGO_API_SALT=...
```

### systemd

```ini
[Unit]
Description=Asterisk to MANGO OFFICE recorder
After=network.target asterisk.service

[Service]
Type=simple
WorkingDirectory=/opt/asterisk-ami-recorder
# the secrets: either a .env next to config.yaml, or an EnvironmentFile
EnvironmentFile=-/etc/asterisk-ami-recorder.env
ExecStart=/opt/asterisk-ami-recorder/.venv/bin/python -m mango_recorder --config config.yaml
Restart=always
RestartSec=5
User=asterisk
Group=asterisk

[Install]
WantedBy=multi-user.target
```

With the `.env` file next to `config.yaml` the `EnvironmentFile` line is not
needed at all; it is only there for the setups that keep the secrets in
`/etc`. The leading `-` makes systemd ignore the file when it does not exist.

The service user must be able to **read and delete** the recordings in the
Asterisk monitor directory:

```console
chgrp -R asterisk /var/spool/asterisk/monitor
chmod 750 /var/spool/asterisk/monitor
```

## 3. Configuration

`config.example.yaml` documents every option. The important ones:

| Option | Meaning |
|---|---|
| `mysql.database` / `mysql.table` | the schema and the name of the detection table (`asterisk` / `detectionm`) |
| `calls.database` / `calls.table` | the schema and the name of the calls table; an empty `calls.database` puts it in the schema of the detection table |
| `detection.channel_column` / `crmid_column` | `channel` / `crmid` |
| `detection.direction_column`, `member_id_column`, `enabled_column` | left empty → auto-detected in `information_schema` |
| `detection.extension_column` | the extension of the employee behind the channel — left empty → auto-detected in `information_schema` |
| `detection.match_mode` | `auto` = exact, then base name (`PJSIP/7001` matches `PJSIP/7001-00000001`), then glob (`PJSIP/7001*`) |
| `detection.default_direction` | fallback when the AMI events do not reveal the direction |
| `detection.network_channel_patterns` | the channel names that belong to the network (the trunks) |
| `detection.network_contexts` | the Asterisk contexts that belong to the network — see below |
| `detection.extension_number_ranges` | the number range of your extensions, e.g. `["101-599"]` — see below |
| `detection.peer_number_ranges` | the number range of your extension peers, e.g. `["00401-00999"]` |
| `detection.peer_outbound_digit_lengths` | the length of the dialled number that means "the call went out" |
| `detection.peer_internal_digit_lengths` | the length of the dialled number that means "an internal call" |
| `detection.upload_internal_calls` | `true` = a call that stays inside the PBX is recorded and uploaded like every other call |
| `detection.internal_numbers` | the numbers of **your own lines** that the recorder has not seen yet (the mobiles the office forwards the calls of an employee to): a call to one of them is an internal call — not uploaded, but tracked |
| `detection.snapshot_interval` | **not used any more** — the recorder asks Asterisk for the channels of the PBX (`CoreShowChannels`) when a monitored channel enters a bridge. The option is still accepted, so an old configuration file keeps working; a value that is not `0` is reported at the start |
| `recording.directory` | the directory of the recorder — the recordings are written there and looked for there |
| `recording.use_absolute_paths` | `true` = Asterisk gets the full path of the files, so it writes them into `recording.directory` |
| `recording.asterisk_conf` | empty = the monitored directory of the PBX is not looked at; set a path to look there too |
| `recording.extra_directories` | other directories that are searched for the recording files |
| `recording.search_spool` | `true` = the whole spool of Asterisk is searched as a last resort |
| `recording.mode` | `split` (r/t files → stereo WAV) or `interleave` (`.raw` with `D` → stereo WAV) |
| `recording.start_on` | `answered` (default) or `created` |
| `recording.split_on_transfer` | `true` = every leg of a transferred call is recorded on its own |
| `recording.request_mixmonitor_id` | `true` = ask Asterisk for the id of the recorder, so that only our MixMonitor is stopped |
| `recording.stereo_order` | `rx_tx` → track 1 = what the described channel **hears**, track 2 = what it **says** |
| `recording.keep_files` | **debug switch**: `true` keeps the WAV and the source files |
| `recording.cleanup_stale_files` | `true` = the files of the former calls are removed when the service starts |
| `calls.retry_min_age_seconds` | a row of the calls table that is younger than this is not retried — it belongs to a call that is being uploaded right now |
| `mango.id_field` | `user_id` (subscriber id) or `member_id` (deprecated) |
| `mango.employee_side` | which track holds the employee: `tx` (it speaks) or `rx` (it hears) |
| `mango.member_channel` | `auto` (derived from `employee_side`), or `1` / `-1` |
| `mango.diarization` | `false` for a stereo file, `true` for a single channel file |
| `timezone` | the timezone of the timestamps — empty = the local time of the server |

**An option that is written twice is reported.** YAML takes the last value of
a key that appears twice and says nothing about it — the first line is dead
and nobody notices. The recorder writes a warning at the start:

```
WARNING the option 'direction_rule' is set twice in the config file - the last value is used, the first one is dead
```

### The detection table

`asterisk`.`detectionm` says which channels are recorded and who they belong
to. The `extension` column is optional and auto-detected — it is the
**extension of the employee behind the channel**, which is not always the
number in the channel name:

| channel | extension | crmid | |
|---|---|---|---|
| `SIP/307` | `307` | 300052407 | the extension itself |
| `SIP/00607` | `307` | 300052407 | the peer 00607 belongs to 307 |
| `SIP/isp0` | — | 300052407 | a trunk, no employee behind it |

The three values together are all the recorder needs: `00607`, `307`,
`300052407` — the number, the extension, the MANGO user id.

With the `extension` column present, **the table decides** what a channel is:

| Row | The channel is | Direction |
|---|---|---|
| `extension` = the number of the channel | an extension | `OUT` — the employee called |
| `extension` is set but different | a **peer** | the dialled number decides |
| `extension` is empty | a trunk | `IN` — the call came from the network |

Without the column the numbering plan (`extension_number_ranges`,
`peer_number_ranges`) and then the channel names and the contexts decide, as
before.

The column also fixes the MANGO lookup: `--check-crmid` finds the employee of
`SIP/00607` by the extension `307`, so the row is checked against the right
user id instead of being reported as unknown.

#### The channel has to be the name that Asterisk gives the channel

The `channel` column is matched against the **channel name of the running
call**, not against the device behind it.  A peer that is dialled through a
pattern (`Dial(SIP/sev_porno/89110840162)`) creates the channel
`SIP/sev_porno-00002067` — the device id of the registration
(`59ed66490fad3c652f21c07a6ec54bfa@…`) never appears in a channel name and
can therefore never match.

Three ways to write the channel, all of them work:

| `channel` | matches |
|---|---|
| `SIP/sev_porno` | the base name of `SIP/sev_porno-00002067` |
| `1010` | every channel whose number is 1010 (`SIP/1010-00002068`) |
| `307a` | every channel whose name is 307a (`SIP/307a-00003372`) |
| `SIP/sev*` | every channel that starts with `SIP/sev` (glob) |
| `SIP/sev_porno-00002067` | exactly this channel (the uniqueid changes) |

**The id behind the dash is hex.** Asterisk names a channel
`SIP/1010-0000363c` — the id is a counter in hex, so it ends with a letter
from time to time. Only a suffix of digits would hide every channel whose id
has one (about two of every five calls); the recorder strips a suffix of
hexadecimal characters, so `SIP/1010-0000363c` is the channel `SIP/1010`.

The service logs the rows of the table at startup and every channel that
matches no row (at DEBUG level), so a mismatch is visible in the log:

```
INFO  detection row: channel=SIP/sev_porno          crmid=2313123      extension=1010
DEBUG channel SIP/1010-00002066 matches no row of the detection table (rows: 00607, 1010)
```

A pattern in `config.yaml` (`detection.network_channel_patterns`) does **not**
detect anything: it only classifies the direction of a channel that the
table has already found.

### Direction, `from` and `to`

The direction is resolved in this order:

1. **A `direction` column in the detection table** (auto-detected) wins.
2. **`detection.direction_rule`** decides how the AMI events are used:
   * `origin` (default) — the `Dial` events build the call graph, both halves
     of a `Local/` pair count as **one** leg, and the call is followed
     *upstream* to the leg it came from. That leg is a network leg when it
     matches `detection.network_channel_patterns`, was created in one of the
     `detection.network_contexts`, or carries a number that is outside
     `detection.extension_number_ranges`; otherwise it was placed **OUT** by
     an internal extension. A leg that carries a **peer** number is decided
     by the number that was dialled — see below.
     This matters because a `Local/` channel is never the outer leg of a
     call: its own `Dial` role would always say "IN".
   * `dial` — simple rule: the described channel is the `Dial` `Source` →
     **OUT**, it is the `Destination` → **IN**.
3. **The `Dial` role of the described channel** decides when the origin leg
   cannot be classified — a leg without a number, e.g. a named peer
   `SIP/sev_porno`. The same peer carries the calls **in and out**, so it is
   neither an internal extension nor a trunk: the described channel was
   called → **IN**, it called → **OUT**.
4. **`detection.default_direction`** is used when nothing else is known; the
   audit record then says `"direction_source": "default"`.

`from` is the caller id of the origin leg, `to` is the connected line of the
far end of the call (the last leg that does not dial onwards). With the setup
above — employee 307 talking to the number 00607 — `from` is `307` and `to` is
`00607`, the number as it was dialled on the trunk. When nothing else is known,
`to` is the number of the described channel (the number that was dialled to
reach it).

**The numbers of a call come from the dial edges of that call.** The recorder
sees the dial edges of the whole PBX — an edge of another call must not decide
the numbers of this one. An inbound call that followed an outbound one used to
take the number the outbound call dialled as its own `to`: the customer called
himself. The edges are therefore selected by the **linkedid** of the call
(`_call_edges`); when the linkedid of a call is not known, only the edges of
the described channel are used.

The audit record always shows how the answer was reached:

```json
"direction": "IN", "direction_source": "ami:origin:network",
"dial_direction": "IN", "origin": "SIP/trunk-00000009"
```

If `direction_source` says `ami:origin:internal` for a call that was really
incoming, your trunk endpoints are not named like the default patterns — list
them in `detection.network_channel_patterns` (e.g. `["SIP/mysite-trunk*"]`).

#### Trunks that are named after the number

Many PBXes name the trunk leg after the number that was dialled:
`SIP/00607-00000009`. No name pattern can match that — the number changes
with every call — so the recorder cannot tell a trunk from an extension by
its name alone. There are two ways out, and they can be combined.

**By the Asterisk context.** A trunk that receives a call from the network is
created in the inbound context of your dialplan:

```yaml
detection:
  network_contexts:
    - "from-trunk"
    - "from-pstn"
```

Every channel is tracked with the context it was created in (`Newchannel` →
`Context`), and a leg that was created in one of these contexts is a network
leg even when its name matches nothing.

**By your numbering plan.** This is the surest way when the extensions have
their own number range:

```yaml
detection:
  extension_number_ranges:
    - "101-599"
```

A channel whose number is inside one of these ranges is an internal
extension; every other numbered channel is a network leg. The **length is
part of the range**, which is what keeps the two apart when the digits are
the same:

| Channel | Number | Range | Result |
|---|---|---|---|
| `SIP/307-00000001` | `307` | 3 digits, 101‑599 | extension → `OUT` |
| `SIP/00607-00000009` | `00607` | 5 digits | network → `IN` |
| `SIP/isp0-00000001` | — | no number | the name or the context decides |

`307` is inside `101-599`, `00607` is not — it is five digits long, so it
cannot be an extension, no matter that it reads as 607. The peers of your
extensions (`00401-00999`, the trunk access code in front of the number) are
therefore classified as network legs automatically.

With the numbering plan alone, and without a single name pattern: a call
that arrives on `SIP/00607` and is answered by extension 307 is `IN`, and a
call that 307 makes to `SIP/00607` is `OUT`.

#### Extension peers: the dialled number decides

A **peer** is not a trunk. `00401-00999` are the parallel numbers of your
extensions, and a call whose **first channel** is a peer is decided by the
number that was dialled:

```yaml
detection:
  extension_number_ranges: ["101-599"]        # your extensions
  peer_number_ranges: ["00401-00999"]         # the peers
  peer_outbound_digit_lengths: [7, 10]         # -> OUT
  peer_internal_digit_lengths: [3, 4]          # -> an internal call, skipped
```

| First channel | Dialled number | Result |
|---|---|---|
| a peer (`SIP/00607`) | 7 or 10 digits | `OUT` — the employee called out |
| a peer (`SIP/00607`) | 3 or 4 digits | an internal call — **skipped**, not uploaded |
| a trunk (`SIP/isp0`) | any | `IN` — the call came from the network |
| an extension (`SIP/307`) | one of our own extensions | an internal call — **skipped**, not uploaded |
| an extension (`SIP/307`) | any | `OUT` — the employee called |

An internal call is detected and recorded, but it is never sent to MANGO:
the recording files are deleted, **nothing is written into the calls table**,
and the audit log says `"skipped": true`.

**An internal call can be uploaded all the same.** With

```yaml
detection:
  upload_internal_calls: true
```

a call that stays inside the PBX is recorded, written into the calls table
and uploaded like every other call. Every bridge of the call then gets its
own recording (with `recording.split_on_transfer: true`): the employee of
the detection table talks to a colleague, the call is transferred and the
colleague comes back — three bridges, three recordings, three uploads.

The speech recognition then hears the colleague of the employee as well: the
recording of the bridge with the colleague contains both voices. That is the
price of the option.

The number that was dialled is the `DialString` of the `Dial` event —
`Dial(SIP/1010)` gives `1010`, `Dial(SIP/sev_porno/89110840162)` gives
`sev_porno/89110840162`. When the dialplan dials the **access code** of a
peer (`Dial(SIP/00607)`), the extension behind that code is the number that
was dialled — the peer `00607` belongs to the extension `307`, so a call from
`00993` to `307` is internal.

The `direction_source` of the audit record tells which rule decided:

| `direction_source` | Meaning |
|---|---|
| `ami:origin:network` | the first channel is a trunk → `IN` |
| `ami:origin:internal` | the first channel is an extension → `OUT` |
| `ami:origin:internal:internal` | the first channel is an extension and the dialled number is one of ours → skipped |
| `ami:origin:peer:outbound` | the first channel is a peer, the dialled number is long → `OUT` |
| `ami:origin:peer:internal` | the first channel is a peer, the dialled number is short → skipped |

The numbering plan is only used when it is configured — without
`extension_number_ranges` and `peer_number_ranges` the channel names and the
contexts decide, as before.

#### The pure channel rule

`detection.direction_rule: "channel"` decides everything with the **channels**
of the call — no number, no `extension` column, no numbering plan:

| rule | what it looks at | result |
|---|---|---|
| the role of the described channel in the `Dial` event | source → the employee called out, destination → the call came in | `OUT` / `IN` |
| the far end of the call | a network channel → the call left the PBX, any other channel → the call stayed inside | internal → **skipped** |

```yaml
detection:
  direction_rule: "channel"
  network_channel_patterns: ["SIP/sev*"]   # your trunks: everything else is yours
```

For the three calls of a PBX that has the trunk `SIP/sev_porno` and the
extensions `00607`, `307a` and `00993`:

| call | described channel | far end | result |
|---|---|---|---|
| the employee calls out | `SIP/00607` (source) | `SIP/sev_porno` (a trunk) | `OUT` — stored and uploaded |
| a customer calls in | `SIP/00607` (destination) | `SIP/sev_porno` (a trunk) | `IN` — stored and uploaded |
| an employee calls a colleague | `SIP/00607` (destination) | `SIP/00993` (not a trunk) | internal — skipped |

The price of the rule: **every far end that is not a declared trunk is treated
as internal**, so a call to another PBX that is not a trunk of yours would be
skipped. Declare your trunks in `network_channel_patterns` (or in
`network_contexts`) and the rule is exact.

#### The linkedid rule: the channels of a call, no Dial event

`detection.direction_rule: "linkedid"` decides with the **channels of the call**
and nothing else — no `Dial` event is needed, so a lost or delayed `DialBegin`
cannot turn an inbound call into an outbound one:

| what | how |
|---|---|
| the channels of one call | the Asterisk `linkedid` connects them |
| the leg the call came from | the **first** channel of the call: a network channel → `IN`, any other channel → `OUT` |
| whether the call left the PBX | the **far end** of the call: a network channel → it left, a channel of ours → the call stayed inside → internal → skipped |
| the recording starts | when the monitored channel joins the bridge (`recording.start_on: "bridged"`) |

**Only the channels we care about count**: the channels of the detection table
and the channels of the network (the trunks). Everything else is the middle of
the call and is ignored:

* the **Local channels** of a transfer — Asterisk makes two of them and swaps
  them to connect the ends of a transferred call. They are neither the origin
  nor the far end of the call;
* a channel that **only appears in the dialplan** — an employee the recorder
  does not know. It must not turn a call to a trunk into an internal call.

A trunk always wins: when the call has a trunk among its channels, it left
the PBX, whatever else the dialplan did with it. A call that stays inside the
PBX (the far end is an extension of yours) is internal and is never uploaded —
unless `detection.upload_internal_calls` is on.

```yaml
recording:
  start_on: "bridged"                     # answered | created | bridged
detection:
  direction_rule: "linkedid"
  network_channel_patterns: ["SIP/sev*"]  # your trunks
```

For the three calls of your PBX — the trunk `SIP/sev_porno`, your channels
`00607` and `307a`, the extension `00993`:

| call | first channel | far end | result |
|---|---|---|---|
| the employee calls out | `SIP/00607` | `SIP/sev_porno` (a trunk) | `OUT` — stored and uploaded |
| a customer calls in | `SIP/sev_porno` (a trunk) | `SIP/00607` | `IN` — stored and uploaded |
| an employee calls a colleague | `SIP/00993` | `SIP/00993` (not a trunk) | internal — skipped |

The `direction_source` of the audit record says which rule decided:
`ami:linkedid:network`, `ami:linkedid:extension` and `ami:linkedid:internal`.

If the described channel of such a call is the trunk leg itself
(`SIP/00607`), put a pattern for it into `detectionm` and set the
`direction` column of that row, or use the `dial` rule
(`detection.direction_rule: dial`), which decides from the role the channel
had in the `Dial` event: source → `OUT`, destination → `IN`.

#### A call to one of your own lines

The office forwards the calls of an employee to his cellphone. The PBX dials
the mobile from the channel of the extension, with the caller id of the office
(`7 (495) 589-27-09`) — the recorder sees an **outbound** call to a number that
is eleven digits long. It is not a customer call: it is a call to one of **your
own** lines.

**The recorder learns your numbers.** Every one of your channels presents the
number of its line — the mobile of a colleague, the number of the office. The
recorder remembers those numbers and treats a call to them as an internal call.
The numbers change, so they cannot be written into the config file:

```
INFO the number 78126454050 is one of our own lines (the channel SIP/00993-00003370 presents it)
```

A call that **one of your own channels placed** to such a number is an
**internal call**: it is not uploaded, and the row of the calls table gets the
status `skipped` with the reason in the `error` column. The `direction_source`
of the audit record is `ami:number:internal`.

A **customer** that calls one of your numbers places the call from the trunk:
that call is a customer call and it is uploaded. The recorder knows who
dialled it — the `Dial` event says.

The numbers can also be written in the config file, for the lines the recorder
has not seen yet:

```yaml
detection:
  internal_numbers:
    - "78126454050"                 # the mobile of a colleague
    - "78126454060-78126454070"     # a range of numbers
```

The check comes before every other rule: a call to one of your own lines is
never a customer call, whatever the channel or the rule says. It also wins
over `detection.upload_internal_calls`: that option is about the calls that
stay **inside** the PBX, a call to the mobile of a colleague leaves it.

#### The picture of a call: what Asterisk says about the channels

The recorder asks Asterisk for the channels of the PBX **on demand** — the
`CoreShowChannels` action — when a monitored channel enters a bridge. That is
the moment the recorder needs to know who the other end of the call is. There
is no polling: the PBX is not asked again and again, it is asked when the
recorder has a question.

The answer is one `CoreShowChannel` event per channel, and it says more than the
events of a single channel do:

| header | what it is |
|---|---|
| `Exten`, `Context` | the dialplan extension the channel is running, the context it runs in |
| `Linkedid` | the main id of the call — it groups the channels into the calls |
| `BridgeId` | the bridge the channel is in — the other side of it is the peer |
| `Application`, `ApplicationData` | what the channel is doing (`Dial` and the number it dialled) |
| `CallerIDNum`, `ConnectedLineNum` | the numbers the two ends see |

The query runs in the background — the recorder is attached to the channel
without a delay — and the answer is waited for when the leg is written, because
that is where the direction of the call is decided.

The recorder logs the picture of every call it records:

```
INFO the picture of the call SIP/00687-0000809f (linkedid 1797511007.61937): 3 channel(s)
INFO   SIP/sev_porno-00008048: uniqueid=1797511007.61937 exten=1 context=sev_porno_in caller=84992363467 connected=74955892709 bridge=bridge-1 app=Dial state=6
INFO   Local/316@karex_main-00000487;2: uniqueid=1797511007.61940 exten=316 context=karex_main caller=84992363467 connected=387 bridge=bridge-1 app=Dial state=6
INFO   SIP/00687-0000809f: uniqueid=1797511007.61938 exten=387 context=karex_170 caller=84992363467 connected=74955892709 bridge=bridge-1 app=Dial state=6
INFO   the other side of the bridge of SIP/00687-0000809f is SIP/sev_porno-00008048
```

That is the calibration of the call: the trunk leg, the Local channels of the
IVR and the extension of the employee, each with the number it presents. A
forwarded call and a customer call look the same in the events of a single
channel — here they do not.

The **linkedid** is the key: it groups the channels of one call, also the
ones the recorder never saw an event for (the trunk leg, the Local channels
of an IVR). The bridge says who talks to whom.

The linkedid is also the **uniqueid of the oldest channel** of the call — so
the channel whose uniqueid is the linkedid is the leg the call came from.
That is exact, where "the first channel of the events" is only a guess: the
events of two channels do not always arrive in the order the channels
appeared. The `linkedid` rule of the direction uses it.

The `Cdr` event is the calibration — Asterisk's own view of the finished
call:

```
INFO the CDR of SIP/00687-0000809f: src=84992363467 dst=74955892709 exten=387 context=karex_170 linkedid=1797511007.61937 disposition=NO ANSWER duration=51
```


### Where the recordings are looked for

The recorder uses **only** the directory of its configuration
(`recording.directory`). Asterisk gets the **full path** of the files
(`recording.use_absolute_paths`), so the recordings are written there and
looked for there — the monitored directory of the PBX is never searched:

```
Action: MixMonitor
Channel: SIP/1010-00002074
Options: r(/var/spool/asterisk/monitor/dan/mango_406797983_1797241094.19578_1797241032.19560-rx.wav)t(/var/spool/asterisk/monitor/dan/mango_406797983_1797241094.19578_1797241032.19560-tx.wav)i(MANGO_MIXMONITOR_ID)
```

**The name of a file carries the ids of the call.** It is built as

```
mango_<crmid>_<uniqueid>_<linkedid>[_<leg>].wav
```

| part | what it is |
|---|---|
| `mango` | `recording.filename_prefix` |
| `406797983` | the `crmid` of the detection table |
| `1797241094.19578` | the **uniqueid** of the channel, written the way Asterisk writes it |
| `1797241032.19560` | the **linkedid** of the call, written the way Asterisk writes it — the id that connects the channels of one call |
| `_2` | the leg, when the call was transferred |

Both ids are written **unchanged**, the dot included, so that the same search
finds the call in the log of Asterisk and its files in the recording
directory:

```
grep 1797241032.19560 /var/log/asterisk/messages   # the events of the call
ls /var/spool/asterisk/monitor/dan/ | grep 1797241032.19560   # its files
```

The name stays below 64 characters (`mango_406797983_1797241094.19578_1797241032.19560_2-rx.wav`),
so that Asterisk and MANGO can handle it. A name that would be too long is
cut at the linkedid — the uniqueid and the leg are always there.

**The options are not separated by commas.** Asterisk builds the arguments of
the application as `file,options,command` and cuts that string into three
parts at every comma that is not inside brackets. With
`r(a),t(b),i(VAR)` the application would see

| part | value | what Asterisk does with it |
|---|---|---|
| file | *(empty)* | the mixed stream, not written |
| options | `r(a)` | the receive file — and nothing else |
| command | `t(b),i(VAR),` | **run as a shell command** when the recording is over |

So the transmit file was never written, the `i()` option was lost (and with it
the id of the recorder — Asterisk answers the action without a
`MixMonitorID`), and Asterisk tried to execute the rest of the options as a
shell command. The options are therefore sent **without** commas; the option
parser of Asterisk reads them one after another and ignores a comma anyway.

`recording.mixmonitor_options` may still be written with commas in the
configuration (`"b,S"`); they are removed before the action is sent.

A relative name would land in the monitored directory of Asterisk
(`…/monitor/`), while the recorder looks in `…/monitor/dan/` — the two would
never meet. With the full path both are the same directory.

`recording.extra_directories` adds other directories to the search, and
`recording.asterisk_conf` (empty by default) adds the monitored directory of
the PBX. Without them nothing else is looked at.

If the files are not there, the log says where they were looked for and what
each directory holds:

```
WARNING the recording files of SIP/1010-00002074 are not there: mango_406797983_1797241094.19578-rx.wav, …
WARNING   /var/spool/asterisk/monitor/dan: 3 file(s): mango_406797983_1797241094.19578-rx.wav.wav, …
```

**The recording directory is emptied again.** The two mono files of a leg and
the stereo WAV that was merged from them are deleted when the leg is done —
also when the leg failed, so that a call that could not be uploaded does not
fill the disk of the PBX. The only files that stay are the stereo WAVs of the
uploads that failed (`recording.keep_failed_files`): they are uploaded again
later.

**The files of the former calls are removed at the start.** A call whose
recorder was not stopped leaves its files behind: they are useless, because
Asterisk never closed them, and the recording directory grows without bound.
The service therefore removes them when it starts — only the files of the
recorder itself (the ones that begin with `recording.filename_prefix`) and
only the ones that are older than the start of the service, so that a call
that is running now is never touched. Turn it off with
`recording.cleanup_stale_files: false`.

### The recorder is stopped before the channel is gone

Asterisk destroys a channel a few milliseconds after the bridge is left. A
`StopMixMonitor` that arrives after that is answered with **“No such channel”**,
and the WAV file is never finished. The recorder therefore stops the recorder
as soon as the channel **asks** to hang up (`HangupRequest`,
`SoftHangupRequest`) and when it leaves the bridge — while the channel still
exists. The log shows it:

```
INFO  the channel SIP/1010-00002074 hangs up, stopping the recorder
INFO  recording stopped on SIP/1010-00002074
```

If the channel is already gone, Asterisk closes the recorder with the channel
and writes the files itself; the log then says so, and the recorder waits for
the files (`recording.wait_for_file_seconds`).

**The file is only read when Asterisk has closed it.** Asterisk writes the WAV
header when it opens the file, but it fills the sizes into that header only
when it closes the file — a file that is read too early looks like an empty
recording. The recorder therefore waits until the file does not grow any more
*and* the sizes in its header match the file. A file that Asterisk never closed
is reported as missing instead of being uploaded as an empty recording.

**An empty file is not a recording.** Asterisk writes the header of a
MixMonitor file with the **first frame**: a file that is empty belongs to a
recorder that never got any media — the channel was not bridged, or it was
already monitored by someone else. Such a file is not read: the recorder says
`the recording file is empty` and the row of the call says the same, instead
of uploading a recording without any sound.

### The log of one call

Every step of a call is written to the log at the **INFO** level, so that the
PBX shows what happened to a call and where it stopped. One call looks like
this:

```
INFO  call detected on SIP/00687-00000042 (crmid=406843260, caller=89110840162, extension=307, kind=extension, linkedid=1797241032.19560)
INFO  recording started on SIP/00687-00000042 (leg 1) -> mango_406843260_1797241094.19578-rx.wav, mango_406843260_1797241094.19578-tx.wav
INFO  the channel SIP/00687-00000042 hangs up, stopping the recorder
INFO  recording stopped on SIP/00687-00000042 (leg 1)
INFO  the recording files of SIP/00687-00000042 (leg 1) are ready: rx=mango_406843260_1797241094.19578-rx.wav (196K), tx=mango_406843260_1797241094.19578-tx.wav (184K)
INFO  stereo wav ready for SIP/00687-00000042 (leg 1): mango_406843260_1797241094.19578_1797241032.19560.wav (96000 frames, 6.00s, 8000 Hz, 375K)
INFO  upload ok for SIP/00687-00000042 (leg 1, request_id=4242, result=1000, 375K)
INFO  call #60 stored in detectionm_calls (pending, SIP/00687-00000042)
INFO  the files of SIP/00687-00000042 (leg 1) are removed (3 file(s))
```

| step | the line |
|---|---|
| detection | `call detected on …` |
| the recorder | `recording started on …` / `recording stopped on …` |
| the files | `the recording files of … are ready` |
| the conversion | `stereo wav ready for …` |
| the upload | `upload ok for …` / `upload failed for …` |
| the row | `call #… stored in …` |
| the clean-up | `the files of … are removed` |

The log goes to the standard output and to `log_file` (the file is opened at
the start of the service, and the path is written into the log itself). The
standard output is **line buffered**, so the lines appear in the journal of
systemd right away.

**A leg is closed when the recorder is known.** The `HangupRequest` of a
channel often arrives while the `MixMonitor` action is still on its way to
Asterisk. The leg is not closed then: the names of the files are only known
when Asterisk answers, and the recorder has to be stopped — Asterisk writes
the header of the WAV files only when the recorder is stopped. The recorder
therefore waits for the answer of Asterisk, stops the recorder and writes the
leg:

```
INFO  the leg 1 of SIP/00687-00000042 is closed as soon as the recorder has started
INFO  recording stopped on SIP/00687-00000042 (leg 1)
```

### A channel can carry more than one MixMonitor

A PBX that records its calls in the dialplan runs a **MixMonitor application**
of its own — the main MixMonitor writes into `/var/spool/asterisk/monitor/`.
That recorder is **additional**: the recorder of this service attaches its own
MixMonitor to the channel, writes its own files into its own directory
(`recording.directory`, e.g. `…/monitor/dan/`) and stops **only its own**
recorder.

Every MixMonitor has its own id in Asterisk, and `StopMixMonitor` stops the one
that is named. The recorder therefore asks for that id (`i(MANGO_MIXMONITOR_ID)`
in the options of the action — Asterisk answers it in the `MixMonitorID`
header) and stops **its own** recorder, never the main one of the dialplan.
The option only arrives when the options are sent **without commas** — see
[Where the recordings are looked for](#where-the-recordings-are-looked-for).

**An empty `MixMonitorID` is never sent.** Without an id, Asterisk stops the
*first* MixMonitor of the channel — which may be the one of the dialplan. When
Asterisk does not answer with the id (an Asterisk that does not know the `i`
option), the recorder sends the **uniqueid of the channel** instead: that is
the id of the monitor on the older Asterisk versions, and on the newer ones
the lookup simply fails, so nothing is stopped and the recorder of the dialplan
keeps running. If neither id is known, no `StopMixMonitor` is sent at all —
Asterisk closes the recorder with the channel.

`recording.request_mixmonitor_id: false` switches the id off, for an Asterisk
that does not know the `i` option.

### Legs: a transfer is a new record

A call is not always one conversation. When the call is transferred, the
bridge breaks and a new one is formed, and the recorder treats that as a
**new leg**:

```
Bridge Link    ──► the recording starts
Unlink         ──► StopMixMonitor, the file is flushed, the leg is uploaded
Bridge Link    ──► a new bridge id: a transfer -> a new leg, a new recording
Unlink         ──► the second leg is uploaded
```

Every leg gets its own recording, its own upload to MANGO and its own row in
the calls table. The legs of one call share the Asterisk `linkedid`, so they
can be found again:

```sql
SELECT `leg`, `started_at`, `stopped_at`, `duration_s`, `direction`,
       `from_number`, `to_number`, `status`
  FROM `asterisk`.`detectionm_calls`
 WHERE `linkedid` = '1699999999.7'
 ORDER BY `leg`;
```

The bridge is recognised by its `BridgeID` when the Asterisk version sends
it, and otherwise by the peer channel with its uniqueid — so a transfer is
detected on every version. The `Unlink` of the **old** bridge is ignored when
a new one has already been formed, which is what happens in an attended
transfer.

**The order of the bridge events does not matter.** Asterisk does not always
send the events of a transfer in the same order: the channel can leave the
old bridge **before** it joins the new one. The second leg is recorded in both
cases — the stop of the previous leg must not stop the recorder of the next
one.

**The Local channels are not a leg boundary.** A PBX that transfers with two
Local channels (Asterisk swaps them to connect the ends of the call) does not
really transfer: the monitored channel stays in the call. Such a bridge does
not end the leg and does not start a new one — the recording of the channel
runs through the transfer.

**The hangup of a Local channel does not end the leg either.** Asterisk
destroys the Local channels and makes new ones when the call is transferred:
their `HangupRequest` is the middle of the call, not its end. The recorder
ignores it — otherwise the recorder is stopped in the middle of the
conversation, the files stay empty (Asterisk writes the header of a MixMonitor
file with the first frame) and the call cannot be merged.

**The leg that ends is always written.** When the channel is bridged again,
the recorder of the previous leg is stopped first — a channel must not carry
two MixMonitors, the second one would get no media at all — and the previous
leg is written: its recording is uploaded and its files are removed. A leg
that is only thrown away would leave its files in the recording directory and
its call would never reach MANGO.

**Every target channel of a transfer chain is recorded.** The recorder follows
the *channels* of the detection table, not the call: every target channel that
takes part in a call gets its own recording, and every bridge of that channel
its own leg. A transfer chain can look like this:

```
11221212112 sip/eut  - calls to 00687   -- recorded, uploaded
00687 transfer to 00605 -- not a target -- nothing (no target is on the bridge)
00605 transfers 11221212112 sip/eut to 00608 -- recorded, uploaded
```

The bridge with 00605 produces nothing: there is no target channel on it, so
there is no recorder for it. The customer side is recorded twice — once for
00687 and once for 00608 — and each recording is uploaded on its own.

**The split decides what a bridge means.** With the split on (the default),
every bridge of a target channel is its own recording and its own upload:

```yaml
recording:
  split_on_transfer: true
```

With the split off, the recording of the target channel runs through the
transfer and the whole call stays **one** record and **one** upload:

```yaml
recording:
  split_on_transfer: false
```

Every leg has its own errors: the record of a leg in the audit log shows only
what went wrong with **that** leg.

### Stereo tracks and `member_channel`

`split` mode records two mono files (`r()` = received, `t()` = transmitted) and
merges them into one stereo WAV. Track order is `recording.stereo_order`.

MANGO expects the **employee channel** of a two channel recording to be `1` or
`-1`. With `member_channel: auto` the value is derived from
`mango.employee_side`:

| `employee_side` | track | `member_channel` |
|---|---|---|
| `rx` | track 1 (what the channel hears) | `1` |
| `tx` | track 2 (what the channel says) | `-1` |

Set `mango.member_channel` explicitly (`1` or `-1`) if MANGO uses the opposite
convention for your installation.

### The calls table

`asterisk`.`detectionm_calls` holds the history of every monitored call. It is
not only a log — it makes the upload **durable**:
* the call is inserted with `status = 'pending'` **before** the upload, so a
  crash in between leaves a pending row instead of a lost recording;
* a failed upload keeps its WAV (`recording.keep_failed_files`) and the
  recorder retries it every `calls.retry_interval` seconds, up to
  `calls.max_attempts`;
* `request_id` is the id of the MANGO recognition job, so the result can be
  looked up later.

The row is written before the upload, so the retry loop must not take a row
that belongs to a call that is being uploaded right now — the call would be in
the diary **twice**. Two guards keep that apart:

* a row whose id is in flight (the upload of the call is running) is skipped;
* a row that is younger than `calls.retry_min_age_seconds` (60 by default) is
  skipped as well: a row that fresh belongs to a call that is being uploaded
  right now.

```yaml
calls:
  retry_min_age_seconds: 60       # a younger row is not retried
```

Both tables are named in the configuration, so the schema does not have to be
`asterisk`:

```yaml
mysql:
  database: "asterisk"          # the schema of detectionm
  table: "detectionm"
calls:
  database: ""                  # empty = the schema of detectionm
  table: "detectionm_calls"
```

With `calls.database: "audit"` the history goes to `audit`.`detectionm_calls`
while the channels are still read from `asterisk`.`detectionm`.

```sql
SELECT `id`, `started_at`, `stopped_at`, `duration_s`, `channel`, `linkedid`,
       `leg`, `crmid`, `direction`, `direction_source`, `from_number`,
       `to_number`, `status`, `mango_result`, `request_id`, `attempts`, `error`
  FROM `asterisk`.`detectionm_calls`
 ORDER BY `id` DESC LIMIT 50;
```

The table is optional: if it does not exist, the recorder logs a warning once
and keeps working with the JSONL audit log only (`calls.enabled: false` turns
it off).

**Every detected call gets a row** — the row is written *before* the
recording is looked for. A call whose files cannot be found therefore does not
vanish: the row stays with the status `failed` and the `error` column says why.
An **internal call** (an employee calling a colleague, or a call to one of your
own lines) is not a customer call: it is not uploaded, but it is **tracked** —
the row gets the status `skipped` and the `error` column says why.

**The row does not depend on the order of the teardown.** Asterisk tears a
call down in two different ways, and the recorder writes the row in both:

| what happens | what the recorder does |
|---|---|
| our channel hangs up | `HangupRequest` → the recorder is stopped and the row is written |
| the callee hangs up | the far end sends `HangupRequest` → the recorder of our channel is stopped and the row is written |
| the `Hangup` event is lost | the `Cdr` event of the call closes the leg |

The leg is claimed once, at the moment the call ends, so that a leg that is
closed by two events at the same time still gets exactly one row.

**The table must be writable.** A row that cannot be written is a lost call,
so the recorder says so in the log:

```
ERROR the call SIP/1010-00002080 is NOT in the calls table `siprealtime`.`detectionm_calls` - see the error above
```

`--check` proves that the table can be written: it writes a row, reads it back
and removes it again. It also prints the columns of the table and its last
rows. A table of an older version of `sql/create_tables.sql` keeps working —
the recorder reads the columns that really exist and writes only those — but
the missing ones are better added:

```console
.venv/bin/python -m mango_recorder --config config.yaml --migrate-calls
```

### The time of the call

**Every timestamp is written in the local time of the server the recorder runs
on** — not in UTC. That is the time in the calls table (`started_at`,
`stopped_at`, `created_at`, `updated_at`), the `created` field of the body that
is sent to MANGO and the audit log.

The recorder takes the timezone of the machine itself (`/etc/timezone`, so the
summer time is included). When the server has no timezone of its own, the
offset of the moment is used. A different one can be set in the configuration:

```yaml
# empty = the local time of the server
timezone: "Europe/Moscow"    # a zone of the IANA database
# timezone: "+03:00"         # or a fixed offset
# timezone: "UTC+3"           # the same
```

An unknown name is reported in the log and the local time of the server is used
instead. The length of a call (`duration_s`) does not depend on the timezone:
the recorder measures it with one clock.

## 4. Running and checking

```console
# configuration, detection table, calls table and AMI connection
.venv/bin/python -m mango_recorder --config config.yaml --check

# what the detection table currently contains
.venv/bin/python -m mango_recorder --config config.yaml --dump-table

# add the columns that the calls table does not have yet
.venv/bin/python -m mango_recorder --config config.yaml --migrate-calls

# one signed request to MANGO, with the whole answer (see section 6)
.venv/bin/python -m mango_recorder --config config.yaml --doctor

# run it
.venv/bin/python -m mango_recorder --config config.yaml
```

While it runs:

```console
tail -f /var/log/asterisk-ami-recorder/recorder.log
tail -f /var/log/asterisk-ami-recorder/audit.jsonl
ls -l /var/spool/asterisk/monitor          # recordings appear here
asterisk -rx "core show channels"
```

One audit line per leg:

```json
{"ts":"2026-12-01T21:40:12+03:00","channel":"PJSIP/7001-00000002","peer":"PJSIP/trunk-00000001",
 "uniqueid":"1699999999.7","linkedid":"1699999999.7","leg":1,"crmid":1234,
 "direction":"OUT","direction_source":"ami:dial:Begin","from":"7001","to":"375291234567",
 "start":"2026-12-01T21:39:58+03:00","stop":"2026-12-01T21:40:11+03:00","duration_s":13.0,
 "stereo":{"order":"rx_tx","employee_side":"tx","member_channel":-1},
 "upload":{"ok":true,"result":1000,"request_id":174249520,"http_status":200,"error":null}}
```

## 5. Finding the MANGO user_id

The recognition endpoint wants the MANGO **`user_id`** of the employee in the
`user_id` field of the payload, and the detection table stores exactly that id
in its `crmid` column. The staff list endpoint
(`POST /vpbx/config/users/request`, MANGO OFFICE API 3.7.1) is where the ids
come from — `general.user_id` has to be requested explicitly with
`ext_fields`.

The tool works with the environment alone, no config file needed:

```console
export MANGO_API_KEY='<Уникальный код вашей АТС>'
export MANGO_API_SALT='<Ключ для создания подписи>'

# the whole staff list
.venv/bin/python scripts/mango_users.py

# one employee
.venv/bin/python scripts/mango_users.py 307

# the raw answer of the API
.venv/bin/python scripts/mango_users.py --json
```

A `.env` file works as well — the tool reads the one next to `config.yaml`,
or the one in the current directory:

```console
.venv/bin/python scripts/mango_users.py --env-file /etc/recorder.env
```

```
extension  user_id    name           department  position        email
---------  ---------  -------------  ----------  --------------  ---------------
7001       300052407  Ivan Petrov    IT          lead developer  ivan@example.com
8001       300052408  Pavel Sidorov  -           -               -
```

The same is available from the service itself:

```console
.venv/bin/python -m mango_recorder --config config.yaml --users
.venv/bin/python -m mango_recorder --config config.yaml --user 307
```

### Checking the `crmid` column

`--check-crmid` compares the `crmid` of every detection row with the ids that
MANGO really knows and prints the SQL that repairs the wrong ones:

```console
.venv/bin/python -m mango_recorder --config config.yaml --check-crmid
.venv/bin/python scripts/mango_users.py --check-crmid --config config.yaml
```

```
channel               crmid      extension  status   mango user_id  name
--------------------  ---------  ---------  -------  -------------  --------------
PJSIP/7001            300052407  7001       ok       300052407      Ivan Petrov
PJSIP/8001            999999     8001       wrong    300052408      Pavel Sidorov
PJSIP/trunk-1         12345      trunk-1    unknown  -              -

2/4 crmid value(s) are known to MANGO.

UPDATE `asterisk`.`detectionm` SET `crmid` = 300052408 WHERE `channel` = 'PJSIP/8001';
```

The status of a row is:

| Status | Meaning |
|---|---|
| `ok` | the `crmid` is a `user_id` that MANGO knows |
| `wrong` | the extension is known, but the stored `crmid` is not its id — the SQL fixes it |
| `unknown` | neither the id nor the extension is known to MANGO (a trunk, a number that was deleted) |

The extension of a channel is taken from its name: `PJSIP/7001-00000001` →
`7001`, `Local/8001@detection` → `8001`. A `wrong` row is matched by that
extension, so a `Local/` channel of an employee is checked as well. With the
`extension` column of the detection table the extension of the row is used
instead, so the peer `SIP/00607` is checked against the employee 307.

## 6. MANGO OFFICE: authentication and limits

### Authentication

Every request to the VPBX API is signed:

```
sign = sha256(vpbx_api_key + json + vpbx_api_salt)
```

* `vpbx_api_key` — «Уникальный код вашей АТС» → `mango.api_key`
* `vpbx_api_salt` — «Ключ для создания подписи» → `mango.api_salt`. It is
  **never sent**, it only signs the request.
* `json` — the exact JSON body that is sent in the `json` form field.

Both values are in the personal account: **ВАТС → Интеграции → API коннектор**.
They are different strings — do not mix them up.

```console
export MANGO_API_KEY='<Уникальный код вашей АТС>'
export MANGO_API_SALT='<Ключ для создания подписи>'
```

The signature is calculated for **every** request (`mango_api.py:118`). The body
is serialised compactly and ASCII only, exactly like the `json_encode()` of the
reference PHP implementations, and the very same bytes are hashed and sent.
The signed body is stored in the calls table, so a retry sends byte for byte
the same request.

If your installation really uses a fixed signature, put it in `mango.sign` and
it is sent as is instead of being calculated.

### Limits (checked before the upload)

* WAV, uncompressed; the script always sends a 16 bit PCM WAV
* ≤ 100 MB, ≤ 30 min, ≥ 10 kB/s, ≥ 128 kbps (8 kHz stereo 16 bit = 256 kbps)
* the file name is latin and ≤ 64 characters: `mango_<crmid>_<uniqueid>_<linkedid>.wav`
* the result code is evaluated: `1000` = accepted, `3103`/`3104`/`3109`/
  `3129`/`3300`/`5000`/`5008`/`5228` and HTTP 413 are reported as errors
* a wrong signature is an authorisation error (HTTP 401/403 or a result code
  outside the table) — check `mango.api_key` and `mango.api_salt` first

### HTTP 401: what it really means

MANGO does **not** answer a wrong request with 401.  A wrong request is
answered with a **3xxx code inside the JSON body** (`3100`, `3103`, `3104`,
…) and an HTTP code of the 2xx/4xx class.  **HTTP 401 comes from the
authorisation layer**, and it has three possible reasons:

| What the server answers | What it means | What to do |
|---|---|---|
| `{"name":"Unauthorized","message":"Your request was made with invalid credentials.",...}` | the api key, the salt or the signature do not match, **or** the source IP is not allowed for the API connector | check `mango.api_key` («Уникальный код вашей АТС») and `mango.api_salt` («Ключ для создания подписи») in **ВАТС → Интеграции → API коннектор** — they are different strings, do not mix them up; check that the key belongs to this ВАТС and was not regenerated; add the source IP of the Asterisk host to the list of allowed addresses |
| `{"result":3100,...}` / any 3xxx | the request itself is wrong — the endpoint, a parameter or the body | the `fields` of the answer name the parameter that is wrong |
| `{"result":5201}` | the API connector is not connected to the ВАТС | connect it in the personal account |

And the trap: **MANGO allows one invalid request per two minutes.**  The
second invalid request inside that window is answered with **HTTP 401**, and
every further request is rejected for two minutes.  A recorder that retries
therefore hides the real error (the 3xxx code) behind a 401 that is only the
block.  So the first thing to do after a 401 is to **wait two minutes without
a single request** and then send exactly **one** request and read its body.

#### The doctor

```console
# one signed request, everything printed
python3 -m mango_recorder --config config.yaml --doctor

# the same as a script, without installing the package
python3 scripts/mango_doctor.py --config config.yaml

# wait out the block first, then send exactly one request
python3 scripts/mango_doctor.py --config config.yaml --wait 130

# the upload endpoint with a real file
python3 scripts/mango_doctor.py --config config.yaml --wav call.wav

# only the local checks, no request at all
python3 scripts/mango_doctor.py --config config.yaml --no-request
```

The doctor prints the URL, the fingerprint of the two secrets (never the
secrets themselves), the IP address this host uses to reach the API, the
negotiated TLS version, the status, the **complete body** of the answer and
what to do next.  The report is written **while it runs**, so a long
`--wait` stays visible; the exit code is 0 when the API accepted the request
and 1 otherwise.

The secrets are read from the environment or from the `.env` next to the
config file - the `mango:` section of the config file may be missing
completely, `MANGO_API_KEY` and `MANGO_API_SALT` are enough.

The recorder does the same: the body of the answer is in the log line and in
the `error` column of the calls table, and after a 401 the client waits
`mango.unauthorized_block_seconds` (120 s) instead of making the block last
longer.

## 7. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `this Asterisk does not expose the MixMonitor AMI action` | Asterisk < 11 or the AMI user lacks the privilege |
| `MixMonitor rejected ... Permission denied` | the `MixMonitor` action needs the `system` or `all` privilege (`manager.conf`: `allow = system,all`) |
| **the calls table stays empty** | run `--check`: it writes a row, reads it back and removes it again. The log says why it does not work (`INSERT command denied`, `Unknown column`, the table does not exist) — `--migrate-calls` adds the columns of an older table |
| `channel SIP/1010-0000363c matches no row of the detection table` | the id behind the dash is **hex**: `SIP/1010-0000363c` is the channel `SIP/1010`. An older version of the recorder only stripped a suffix of digits and lost every channel whose id ended with a letter |
| `the call … is NOT in the calls table` | the MySQL user cannot write into it, or `calls.enabled: false` — the error above says which of the two it is |
| `recording files not ready` | Asterisk did not flush the file, or the service user cannot read the monitor directory — the log names every directory that was searched |
| `the recording files of … are not there` | Asterisk writes into another directory than the one of the recorder: the log lists what every directory holds, see [Where the recordings are looked for](#where-the-recordings-are-looked-for) |
| `StopMixMonitor rejected … No such channel` | the channel was already destroyed — the recorder stops it earlier now, at the hangup request; the files are flushed by Asterisk itself |
| `StopMixMonitor rejected … Could not stop monitoring channel` | Asterisk does not know the id of our recorder: `recording.request_mixmonitor_id` must be `true` and the Asterisk version must know the `i` option. Nothing was stopped — the recorder of the dialplan keeps running |
| `Asterisk did not answer with the id of the recorder` | the options of the action must not contain a comma: Asterisk cuts them off there and the `i()` option is lost — see [Where the recordings are looked for](#where-the-recordings-are-looked-for) |
| `the channel … was already destroyed, Asterisk flushes the recording itself` | the same, only a note: the files are waited for |
| `unhandled error while processing AMI event HangupRequest` | fixed: the events are handled in parallel, the session list is copied before it is walked |
| `upload failed ... 3129` | a mono file was sent; check `recording.mode` and `mango.diarization` |
| `upload failed ... 3300` | `crmid` is not a known MANGO user/member id — `--check-crmid` shows which rows are wrong |
| `upload failed ... HTTP 413` | the file is over the 100 MB limit, or the call was longer than 30 min |
| every upload answers `HTTP 401` | see [HTTP 401: what it really means](#http-401-what-it-really-means) — it is the authorisation layer: wrong key/salt, a source IP that is not allowed, or the block after an invalid request |
| no recording at all | `start_on: answered` and the channel never reaches state 4 → try `start_on: created` |
| the call is detected but never uploaded | it was an internal call: the first channel is a peer and the dialled number is short (`detection.peer_internal_digit_lengths`) — `detection.upload_internal_calls: true` uploads it all the same |
| the direction is wrong for some calls | look at `direction_source` in the audit log, it names the rule that decided |
| `MANGO returned an empty staff list` | the endpoint answered without employees — try `--json` to see the raw answer |

## 8. Files

```
mango_recorder/
├── config.py      configuration model, ${VAR} expansion, validation
├── env.py         the .env file: parsing and loading
├── detection.py   detection table: load, auto-detect columns, channel matching
├── calls.py       calls table: history of the calls, upload state, retries
├── audio.py       raw -> stereo WAV, r/t -> stereo WAV
├── mango_api.py   MANGO OFFICE multipart client and result code handling
├── users.py       MANGO OFFICE staff list, extension -> user_id, crmid check
├── diagnose.py    one signed request, the whole answer, the verdict
├── service.py     AMI event handling, recording trigger, upload, audit log
└── __main__.py    CLI (--check / --dump-table / --migrate-calls / --users / --check-crmid / --doctor)
sql/create_tables.sql   detectionm + detectionm_calls
scripts/
├── mango_request.sh      signed request to any VPBX endpoint (curl)
├── mango_check_sign.py   find out which body a given signature was made of
├── mango_diagnose.py     step by step check of the MANGO credentials
├── mango_doctor.py       diagnose the API: one signed request, the whole answer
└── mango_users.py        the MANGO staff list: extension -> user_id
tests/test_smoke.py      offline test suite (no Asterisk, no MySQL, no network)
config.example.yaml      every option, documented
.env.example             the template of the file with the secrets
```

## 9. Tests

The test suite runs offline — it does not need Asterisk, MySQL or MANGO:

```console
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python tests/test_smoke.py
```

It covers the raw → WAV conversion, the r/t → stereo merge, the channel
matching, the payload and the MANGO signature (including that the bytes that
are signed are the bytes that go on the wire), the staff list parsing and its
signature, the `crmid` check, the calls store and both recording modes, the
answer of the API (the body of a 401 or of a 3xxx answer is kept) and the
block that follows a 401 — and the two things that make a recording work on a
live PBX: the recorder is stopped **while the channel still exists**, and the
files are found in the monitored directory of Asterisk.

