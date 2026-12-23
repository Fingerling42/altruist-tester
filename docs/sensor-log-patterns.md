# Sensor Log Patterns

Use this reference when interpreting evidence or changing a parser.
For a test procedure see the [stand runbook](raspberry-pi-24h-runbook.md).
For the difference between a technical verdict and the operator decision
see [reading the result](../README.md#reading-the-result).

| Source | What it establishes |
| --- | --- |
| [Debug UART v2](#versioned-debug-uart-observations) | The only measurement source for sensor acceptance. Check [settings](#expected-effective-settings), [timing and failure budgets](#events-and-reports). |
| [Ordinary sensor JSON](#full-sensor-json-snapshot) | Diagnostic extraction only. Repeated snapshots cannot establish fresh readings. |
| [HEALTH](#health-contract) and [BUILD](#build-contract) | Runtime counters, reset context and firmware identity. Check BOOT separately for production. |
| [PAYLOAD](#payload-contract) and [Map events](#map-server-selection-and-upload-outcomes) | Transport metadata and route-specific evidence. Sensor values never come from transport bodies. |
| [Display](#display-recovery) and [SD](#sd-uart-diagnostics) | Device reports of refresh attempts and storage operations. Check the actual panel and card separately. |

Release provides operational BUILD and LOG records. Neither a runtime
verbosity change nor the testing channel enables acceptance readings.
Debug BME680 and SCD4x snapshots end with a newline.

BME680 and SCD4x have a minimum 300-second fetch interval. Choose a capture
window that covers the actual configured interval with a margin.

Use [safe diagnostic extraction](diagnostic-procedures.md#safe-extraction-without-devices)
to summarize a log without printing its contents. It reuses the UART parser
to report known metric names, counts and validated identity and status fields.
It excludes unknown keys, raw_fields, credentials and entire matching lines.

JSON examples are available in `tests/fixtures/sensor_json_snapshots.log`.

## Full Sensor JSON Snapshot

The diagnostic `extract` command can recognize this unversioned shape.
The `run` and `batch` commands require [UART v2](#versioned-debug-uart-observations)
for measurements.

```json
{"service_data":{"robonomics_address":"...","signal_strength":-38},"BME280":{"humidity":{"value":65.98633,"intl_name":"humidity","units":"%"},"temperature":{"value":25.51055,"intl_name":"temperature","units":"°C"},"pressure":{"value":101069.1,"intl_name":"air pressure","units":"hPa"}},"ICS43434":{"noiseMax":{"value":84,"intl_name":"max noise","units":"dB"},"noiseAvg":{"value":81,"intl_name":"mean noise","units":"dB"}},"SDS":{"P1":{"value":16.33125,"intl_name":"PM10","units":"ppm"},"P2":{"value":7.33125,"intl_name":"PM2.5","units":"ppm"}}}
```

Firmware source:

- `sensors/bmx280i2c_sensor.cpp`
- `sensors/bmx680i2c_sensor.cpp`
- `sensors/i2s_noise_sensor.cpp`
- `sensors/sds011_sensor.cpp`
- `sensors/scd4x_sensor.cpp`
- `sensors/radsens_sensor.cpp`
- `sensors/tiny_gps_sensor.cpp`
- `sensors/http_altruist_sensor.cpp`

Those sensor fetchers update the shared `sensors_data` document. Full UART
JSON serialization is guarded by `ALTRUIST_BUILD_DEBUG`; it is not a release reading contract.
The common measurement shape is:

```json
{
  "<sensor>": {
    "<metric>": {
      "value": 123.4,
      "intl_name": "...",
      "units": "..."
    }
  }
}
```

Urban JSON sensor fields include:

- `BME280.humidity`, unit `%`
- `BME280.temperature`, unit `°C`
- `BME280.pressure`, unit `hPa`
- `ICS43434.noiseMax`, unit `dB`
- `ICS43434.noiseAvg`, unit `dB`
- `SDS.P1`, unit `ppm`, `intl_name` `PM10`
- `SDS.P2`, unit `ppm`, `intl_name` `PM2.5`
- `service_data.signal_strength`, no measurement object

Other firmware-supported sensors may appear in the same JSON shape:

- `BMP280`
- `BME680`
- `RadSens`
- `GPS`
- `SCD4x`
- `altruist_urban`
- `ZMOD4510`
- `AGS3871`

Parser guidance:

- The parser searches for JSON objects within UART lines, including after
  text prefixes and when several objects are concatenated.
- Treat `service_data` as metadata, not a regular sensor sample, unless a
  later rule explicitly needs RSSI from `signal_strength`.
- For normal sensor objects, emit one sample per metric object that has a
  finite numeric `value`.
- Keep sensor and metric names as printed by firmware at this step.

For Insight, the numeric parser preserves `voc_ppb`, `voc_index`,
`voc_level`, `voc_spikes_today`, `gas_resistance` and `gas_baseline`.
It ignores the text `voc_phrase`. An extracted sentinel or zero gas value
can help diagnose a log. The [full gas checks](#bme680-gas-measurements)
require separate evidence from the driver.

## Physical sensor presence

Physical sensor presence checks require every preset metric from that sensor's
own JSON object (with sensor/metric aliases normalized). For example, SCD4x
temperature/humidity and imported `altruist_urban` pressure cannot confirm BME680;
imported or aggregated readings cannot confirm Urban BME280. Missing pairs fail
acceptance and appear as `missing_sensor_metrics` in `sensor_presence` and in
the report message. `missing_metrics` lists globally absent metric names;
`missing_sensor_metrics` lists every unconfirmed physical sensor/metric pair.
Versioned `_observations` records are the only acceptance measurement source.
In technical captures, `expect.metrics` alone accepts a metric from any
selected physical sensor. An empty expectation set warns. Acceptance modes
require the model's sensor presets and explicit settings. The Insight preset
checks SCD4x CO₂, humidity and temperature plus BME680 temperature, humidity
and pressure. Full Insight acceptance additionally requires gas enabled.

### Technical checks

The tester applies the following checks to accepted readings and runtime
evidence. The [full profiles](../README.md#device-profiles) provide working
examples of each configuration section.

- `[expect]` selects sensor presets and metrics. Presets normalize aliases
  such as `scd41`, `scd40` and `scd4x`, and metric names such as `P1`
  (PM10), `P2` (PM2.5), `noiseAvg` and `noiseMax`.
- `[sensor_ranges.<metric>]` sets finite bounds. `[range_checks]` controls
  unknown metrics. Pressure above 2000 labeled Pa or hPa is divided by
  100 before comparison with hPa bounds.
- `[flatline]` checks distinct values per sensor and metric. Limited
  variation warns. A flat series reaching `fail_after` fails, except for
  selected all-zero environmental series and the [VOC exceptions](#bme680-gas-measurements).
  Distinct measurement identities with equal values count for freshness.
- Uptime decreases and boot counter increases fail runtime checks. An
  initial boot count above one alone does not. `[serial]` sets silence
  thresholds. See also [runtime alerts](#runtime-keyword-alerts).
- `[log_contract]` controls the startup window. Slow readings have
  [separate timing limits](#events-and-reports). `[uploads]` controls
  [Map checks](../README.md#map-checks) independently.

## Health Contract

Observed serial shape:

```text
[HEALTH] uptime=3600 boot=4 heap=219584 rssi=-62 tx=12 errors=0 wifi=1 wifi_errors=0 sensor_errors=0 sd_errors=0 unix_s=1797643600 reset_reason=power_on_reset reset_code=1 crash_valid=0 prev_uptime=0 prev_heap=0 last_section_id=0 last_section=Idle/MainLoop
```

Parser guidance:

- Require the base runtime fields: `uptime`, `boot`, `heap`, `rssi`, `tx`,
  `errors`, `wifi`, `wifi_errors`, `sensor_errors`, and `sd_errors`.
- Parse reset-context fields when present. Missing or invalid optional numeric
  and boolean values remain `null`; zero and `false` are retained.
- Do not drop the whole health snapshot only because reset-context fields are
  missing.
- Let the UART log contract warn separately when reset context is absent
  from both `[BOOT]` and `[HEALTH]`.
- `unix_s` reports device wall time in whole Unix seconds (1–10 decimal
  digits). Retain zero. Missing or invalid values yield null. For a single
  observed boot counter and at most one BOOT event, `startup.host_minus_device_s`
  summarizes each whole UTC receipt second minus the corresponding device
  second, with count, first, last, minimum and maximum. Missing samples are
  omitted. This evidence is independent of uptime, freshness and power-on.

The `dev_metrics` event type and summary keys `dev_metrics_*` / `last_dev_metrics`
refer to parsed `[HEALTH]` records containing runtime/link counters and optional
reset/crash context. HEALTH has no model, last-transmission age, or ESP
temperature field; these are not emitted as empty event fields or summary
temperature extrema. Device model comes from BUILD and identity observations.
A HEALTH record does not confirm sensor validity, IP readiness or sustained
Wi-Fi stability.

## Build Contract

Observed serial shape:

```text
[BUILD] version=R-URB_2026-07-08-testing+abc1234 channel=testing commit=abc1234 model=urban target=esp32c6 language=en profile=release
```

Parser guidance:

- Store `version`, `channel`, `commit`, `model`, `target`, `language`, and
  `profile` in run summary/report.
- Debug sends the same BUILD after periodic HEALTH on USB when logging is
  not muted for Improv. Count identical repeats as build events, never as
  boots. Keep the first receipt time for the startup window. A late capture
  can have a known build and `startup.status=boot_missing` together.
- Treat `channel` as firmware provenance (`stable` or `testing`), not as a
  verbosity switch.
- Treat `profile` as the build profile (`release` or `debug`). USB sensor
  acceptance requires debug: explicit release, unknown profiles and conflicting
  BUILD identity fields exit 2 before sensor rules. Missing BUILD/profile
  metadata warns and retains strict debug UART checks. With `--mode`,
  an explicit non-debug profile stops capture when BUILD arrives. Without
  a mode the tester checks the profile after recording.
- A second uppercase or numeric log tag inside a BUILD record sets
  `spliced = true`. The tester blocks acceptance with `BUILD_DAMAGED`
  and exit 2. Conflicts between intact records take precedence. No sensor
  verdict is assigned. `observed_errors` counts subsystem error messages
  and keyword alerts captured up to that point. Several messages can describe
  one incident. Inspect `sd_diagnostics` and the raw log separately.
- A stage PASS requires a 7–40 digit hexadecimal commit. Production also
  needs a stable or testing channel and `startup.status = power_on`.
  Only a BOOT matched to HEALTH can confirm the power-on reset.

## Payload Contract

Observed serial shape:

```text
[PAYLOAD] channel=datalog encoding=plain encrypted=0 payload_len=56
[PAYLOAD] channel=datalog encoding=cps encrypted=1 payload_len=324
[PAYLOAD] channel=sensors-connectivity encoding=mixed encrypted=1 payload_len=280
```

Firmware source:

- `apis/helpers/message_formatter.cpp`

The firmware formats payloads from `sensors_data`, applying sharing/encryption
flags and selecting temperature/humidity sources where applicable. The tester
records `channel`, `encoding`, `encrypted` and `payload_len` as transport
metadata. PAYLOAD lines contain no sensor values or sample-availability field.
Transport bodies are not measurement inputs. Ciphertext, signatures and
`[PROTO]` are not sensor readings.
Acceptance measurements come only from versioned debug UART observations.


## Malformed PAYLOAD diagnostics

Only `datalog`, `sensors-connectivity`, and `custom-http` are known PAYLOAD
channels. Missing/empty channels (including a bare `[PAYLOAD]`) are classified
as `missing_channel`; other names, including truncated names, as `unknown_channel`.
These records do not contribute to normal payload counts, channel/encoding
statistics, observation records or sensor samples. `custom-http` remains a valid
metadata observation without compact sensor readings. Versioned sensor observations are handled independently of payload metadata.

`summary.json` adds `malformed_payload_observations_count`,
`malformed_payload_observations_by_reason`, and
`malformed_payload_observation_examples` inside `payload_observations`.
The report shows the malformed count; the diagnostic itself adds no verdict
severity and CLI exit codes remain 0/1/2. The first five malformed records also
produce `malformed_payload_observation` events. Each example includes its UTC
time, one-based line number in `serial.log`, reason, allowlisted metadata and
an explicit `truncated` flag; values are capped at 128 characters and each
serialized example at 1 KiB. Fields that exceed the total budget are omitted.
Samples, transport bodies, signatures and unknown fields are not copied into
examples. Further malformed records only increment counters. The complete raw
UART is preserved unchanged in `serial.log`; old artifacts are not rewritten.

## Map server selection and upload outcomes

Map server health GET probes are server-selection diagnostics, not data uploads.
`[CONNECTIVITY] ... stage=health` records are retained in
`events.jsonl` (including `raw_fields`) and counted separately as `health_checks`
and `health_check_reasons` in upload summaries/reports. They do not affect upload
attempts, success rate, failure streaks, or delivery targets. A failed health GET
followed by a successful POST is one successful upload (100%). Health probes
alone cannot satisfy an enabled upload check. Local failures before a POST
attempt are recorded separately from matching HTTP results.

`health_checks` counts parsed structured health events. Current firmware emits
these events only for failed probes; successful GETs remain in verbose Map logs.
A zero counter therefore does not mean that no health GET was performed.

`map_sends` adds a separate view of debug CONNECTIVITY events. Routes are
explicitly marked `route=cps` (protobuf), `route=legacy` (JSON/CSV) or
`route=shared` (failure before route selection). Match on the unsigned
32-bit `seq`. For example, the following transaction records one failed
attempt and one successful attempt for a single send.

```text
[CONNECTIVITY] attempt channel=sensors-connectivity seq=12 route=cps region=global host=example.host
[CONNECTIVITY] failed channel=sensors-connectivity seq=12 route=cps final=0 reason=http_error host=example.host code=500
[CONNECTIVITY] attempt channel=sensors-connectivity seq=12 route=legacy region=global host=backup.host
[CONNECTIVITY] success channel=sensors-connectivity seq=12 route=legacy region=global host=backup.host code=200
```

`final=0` means the CPS failure allows fallback. A final failure carries
`final=1`, including local failures that precede an attempt. A confirmed
HTTP success requires an attempt on the same route and sequence followed
by success with code 200–208. The fallback count is a subset of successes.
Missing or contradictory outcomes leave the sequence incomplete. Untagged
events and regressed sequence numbers are counted separately. No route is
inferred from a host, PAYLOAD, PROTO or HTTP status code alone. A route's
raw event counts can include orphan outcomes. Missing entire sequences
cannot be reconstructed from this summary.

For each route, `attempt`, `success`, `failure` and `http` describe the raw
events. `valid_attempts` counts unambiguous attempts, including pending
attempts. `accepted` counts matched HTTP successes. `success_rate` divides
accepted by valid attempts and is null without attempts. `pending` counts
attempts with no outcome. `unpaired` includes local failures without an
attempt. `ambiguous` counts contradictory sequences on that route, including
duplicate outcomes, conflicting fields or different reported targets.
`targets` lists host names and `reasons` counts failure labels.

For Legacy the firmware emits `attempt` before opening the HTTP connection.
This confirms the start of an attempt even if connection setup fails.
For CPS the check uses only `accepted`. In the example above Legacy has
one valid attempt and CPS has zero accepted sends.

For datalog failures with `reason=rpc_error`, the tester counts nonzero
signed decimal RPC codes (up to ten digits) in `rpc_codes` when present.
The firmware uses zero when it cannot extract a code. The compact batch
entry under `datalog` excludes response messages. The counts are diagnostic
and do not affect acceptance.

## Runtime keyword alerts

Only these complete EPD maintenance lines are exempt from WATCHDOG matching
(case-insensitive, with surrounding whitespace ignored and an optional exact
`[DEBUG] ` prefix emitted by the firmware logger):

```text
[EPD] FULL refresh (watchdog/wake/main) pushed to panel
[EPD] Periodic watchdog: recovering display and scheduling FULL refresh
```

Changed messages or appended failure text retain normal detection. This is not
an exemption for EPD logs in general. Task/interrupt watchdog failures, ESP WDT
boot reset reasons and project watchdog restarts remain severity=fail, as do
other crash/reset keywords. Alerts appear in events.jsonl and summary.json;
the rule engine includes them as `keyword_alerts` findings in summary/report
and the final FAIL verdict (CLI exit 1). Raw serial.log bytes are unchanged.

## Versioned debug UART observations

Capture assembles LF-terminated UART lines across read timeouts before
decoding or parsing. An unfinished tail at the deadline stays in `serial.log`.
A physical line over 65,536 bytes (including LF) is retained there and recorded
as `serial_line_too_long` without parsing its fragments. A run with UART v2
observations treats that overrun as a contract failure.

Acceptance requires `_observations.version` as the JSON integer `2` and uses
only `serial_observation_v2`. One line describes one physical sensor, independent
of uplink, API and SD. Ordinary full JSON remains available to diagnostic
extraction. Version 1, missing observations and malformed records cannot refresh
acceptance measurements through another source. BUILD/BOOT/HEALTH and delivery
checks remain independent. Debug is required for acceptance measurements.

The metadata repeats device_id (12 hexadecimal digits), boot_id (two 1–8 digit
hexadecimal components separated by `-`), model (`urban`/`insight`), sensor,
snapshot_seq, time_ms, cycle_seq, state, reason, settings, channels and failures.
Sensor names are BME280/BMP280/BME680/SCD4x/SDS/ICS43434. Context changes during
capture fail. Snapshot sequence starts at one and advances per sensor even when
a generated line is lost. cycle_seq counts completed external cycles. The
`errors` field is invalid. Failed cycles are separate from diagnostic messages.
An explicit `snapshot_overflow` marker fails without salvaging measurements.

`snapshot_counts` groups accepted publications by profile sensor. `first_seq`
is the first accepted snapshot number in the capture. `received` counts distinct
accepted snapshots, including state changes. `missed` counts skipped numbers
between accepted snapshots of the same sensor within one boot. Counts accumulate
across boots, with a fresh sequence baseline on each boot. Rejected lines can
overlap these gaps. Neither the unobserved prefix nor the tail contributes to
`missed`. The sum across sensors equals `missed_snapshots`.

All clocks and counters accept decimal strings or exact JSON integers, never
booleans or floats. Clocks are monotonic boot milliseconds through 2^42−1,
counters through 2^53−1. Negative/future values and duplicate JSON keys fail.
Limits are 8192 UTF-8 bytes per line and 16 metric fields per sensor. Unknown
extensions are ignored and omitted from structured artifacts; known fields are
validated atomically. No nested values are salvaged from malformed records.

Each known numeric metric has value, optional units and observation with seq,
measured_ms and state. Values must be finite, with integers within ±(2^53−1).
Before its first success a metric has null value/time and seq=0; its state can
be never/warming/waiting/error. This is evidence of state, never a sample.
After success, value/time and seq>=1 remain cached during errors/waits. New equal
values advance identity; a duplicate does not create a sample. An identity may
not change its value/unit/time. New metric identities require successful channel
cycles. Display strings and unknown metric extensions are not samples.

Required metrics (even before first success):

| Sensor | Metrics | Channels |
| --- | --- | --- |
| BME280 | temperature, humidity, pressure | main |
| BMP280 | temperature, pressure | main |
| BME680 | temperature, humidity, pressure; gas_resistance, gas_baseline, voc_ppb, voc_index, voc_level, voc_spikes_today when gas enabled | environment, gas |
| SCD4x | temperature, humidity, co2 | main |
| SDS | P1, P2 | main |
| ICS43434 | noiseAvg, noiseMax | main |

Every channel has cycles_total=ok_total+failed_total, last_ok_ms,
last_failed_ms, last_recovered_ms, state and reason. Timestamps are null before
an event. Counters and timestamps cannot regress. Init errors can have zero
cycles. A failed channel cannot clear to waiting/ok without a new successful
cycle. BME680 environment success remains a sample when gas fails; errors do
not multiply by the number of metric fields. Global state is error while a
channel is in error. Stable reason codes use `[a-z0-9_]{1,64}`; ok uses none,
error requires a non-none reason. Supported states are
never/warming/waiting/ok/error. Waiting/sds_active is not an error.

`failures` contains next_seq and recent, a complete contiguous tail of up to 16
records. Each record has seq, cycle_seq, at_ms, a nonempty unique channels list
and reason. Failure sequence is global per sensor/boot; a shared BME680 failure
has both channels in one record. The parser validates history against channel
failed counters and times, including deltas between snapshots, and rejects
rewritten repeated records. Tail eviction preserves counters without inventing
unseen times. These records are evidence, not an unlimited error journal.

### Expected effective settings

Every UART settings object contains all of these keys:

| Key | Meaning |
| --- | --- |
| fetch_wait_ms | Positive effective wait before external calls |
| measurement_interval_ms | BME/SCD >=300000; SDS >=30000; noise null |
| publication | on_update, or coalesced for noise |
| publish_interval_ms | 0, or 30000 for noise |
| state_min_interval_ms | 1000 |
| gas_enabled | Boolean for BME680; null otherwise |
| sds_warmup_ms / sds_collect_ms | 15000/5000 for SDS and noise with SDS, 0/0 for noise without SDS; null otherwise |
| noise_window_active_ms | 300000 for noise; null otherwise |

The tester compares these with explicit `[observations.settings.SENSOR]` tables
in the selected TOML profile. Null fields are omitted in TOML, not in UART.
Canonical sensor names are case-sensitive. Profiles also require nonempty
`observations.firmware_source` and `observations.settings_rule`. Expectations
are fixed before capture. Unknown profile setting names fail config validation.
The settings tables select the acceptance sensors. Valid snapshots for other
sensors, including unsuccessful discovery of absent hardware, remain diagnostic
UART/events only; they do not produce samples or enter sensor acceptance.
`outside_profile` counts these snapshots by sensor in the observation summary.
Add explicit expected settings to include an optional sensor in acceptance.
An empty settings profile, valid-but-different settings or a settings change stops
capture with CLI 2. This records a setup problem without a device-defect verdict.
Malformed declarations, missing required fields and counter contradictions are
contract failures (CLI 1). Unknown BUILD is retained without inferring a local
firmware revision. Credentials and transport URLs do not belong in settings.

### Noise evidence

For measured ICS43434, both running dBA aggregates advance with each
successful I²S block. Their `seq` and `measured_ms` must match
`main.ok_total` and `main.last_ok_ms`. A failure retains the previous
successful identities. Pausing for SDS does not consume an attempt.
Publication is coalesced, so intermediate block identities do not count
toward `unobserved_updates` for on-update sensors. Missing UART snapshots
are still tracked by `snapshot_seq`. A counter jump alone cannot yield
more than one fresh pair of measurements per snapshot.

ICS43434 additionally requires noise with started_ms, successful_blocks_total,
active_ms_total, last_ok_ms, sds_pause, interval, windows and window_current.
Successful blocks equal main.ok_total. Active time equals elapsed time since
subsystem start minus bounded excluded SDS time; it grows during failures too.
`sds_pause` has cycle_seq, state active/idle, started_ms (nullable) and
excluded_ms_total. One SDS cycle cannot exclude more than warmup+collect.
Repeated/reentered cycles cannot renew this allowance. Without SDS the pause
has zero sequence/exclusion and null start. Unseen pause boundaries are not
proof of exact per-interval exclusion.

`interval` contains start_ms, end_ms, max_gap_active_ms, max_gap_end_ms and
open_gap_active_ms. End equals snapshot time. A consecutive snapshot's interval
starts at the previous snapshot; a snapshot gap cannot be replaced with an
invented zero interval. Open gaps include time since subsystem start before
the first success. Repeated completed windows are immutable.

For controlled sound, the same interval also carries `successful_blocks`
and `level_sum_dba` as a pair. The sum uses each successful block's
integer dBA level (0–255). Both counters restart after each formed
snapshot, including a state transition. For consecutive snapshots the
count must match the change in total successes. After a lost snapshot
it can only account for part or all of that change. A partial pair,
inconsistent count or impossible sum violates the contract. Without the
pair an interval supplies no acoustic response evidence. An empty interval
has zero sum and no mean. Neither field creates an extra sensor sample.

`windows` holds the two last completed consecutive non-overlapping windows:
seq, start_ms, end_ms, active_ms=300000, successful_blocks. `window_current`
is mandatory and has seq, start_ms, active_ms<300000 and successful_blocks.
Window sequences and active time must agree, adjacent boundaries must meet,
and counts cannot exceed cumulative successes. Windows describe statistics of
reads; they do not produce additional noiseAvg/noiseMax samples.

### Events and reports

`events.jsonl` stores sanitized sensor_observation events including state-only
records, channel counters, history, settings and noise evidence.
`samples.jsonl` contains only new successful metrics, with observation identity,
snapshot/measurement times and projected measured_ts. Its ts is host receipt.
The fixed boot mapping projects monotonic device time onto host time; it is not
synchronized UTC. `summary.sensor_observations` and the UART report section
preserve expected_settings, profile_rules, profile_error, issues, accepted
sensor declarations, duplicate/loss counters and latest metric ages. A rejected
profile declaration is retained inside profile_error.declared and its event.
BUILD is saved separately even when unknown or absent.

The acceptance ledger in `summary.sensor_observations.acceptance` preserves
per-boot/sensor baselines, capture/historical/uncertain failed-cycle counts,
rolling failure timestamps and retained findings. Recovery cannot erase a
proven budget violation. At first receipt, host elapsed time and device time
estimate the capture boundary; failures whose attribution is uncertain give
coverage WARN. Only counter increases after the accepted baseline spend the
capture budget. Repeated history is deduplicated. A missing bounded-tail prefix
keeps its counter delta, but its exact times are never invented.

Slow-metric cadence uses the explicit profile's `measurement_interval_ms` T in seconds.
Gaps and freshness WARN at >=T+60 seconds and FAIL at >=2T+300 seconds. First
success warns at >=T+60 and FAILs at >=T+300. Host time extends the last age
without a UART snapshot; HEALTH does not refresh sensor evidence. At least
three distinct successful capture identities per mandatory metric are needed
for a positive cadence result. One or two give coverage WARN. Historical
cache does not count. A sequence jump records incomplete coverage instead of
claiming the full span was a physical measurement gap. Observed delayed
successes and stale cache retain their gap evidence after recovery.

One recovered failed external cycle per channel gives WARN; two within any
rolling 86400000 device milliseconds give sticky FAIL. Gas is independent of
BME680 environmental readings. Repeated fields/records and internal successful
retries do not multiply failures. An unrecovered error at the end fails even
with a single failure or no completed init cycle. Historical errors warn
outside the capture budget; active historical errors still fail. Lost times
produce coverage WARN unless retained timestamps or interval/counter bounds
already prove a breach. Error percentages are not computed from snapshots.

Only complete microphone windows starting at/after the accepted microphone
baseline establish frequency. Each is 300000 active milliseconds: frequency
<2 Hz WARN, <1 Hz FAIL. Historical/partial or missed windows leave coverage
incomplete, and an observed failure remains. Gaps independently WARN at
>=60000 and FAIL at >=300000 active milliseconds. The open gap continues on
host time after the latest snapshot. An active SDS pause grants only its
remaining warmup+collection allowance, capped at 20000 milliseconds per cycle;
repeated/reentered cycle state cannot renew it. The temporal validator rejects
a reset open gap without new successful blocks, including across snapshots.
Noise-window statistics never become metric samples.

The completed run and batch entries include `measurement_coverage.slow`
per expected sensor/metric, excluding activity-only channels. The reference
count is floor(duration / configured interval). An early first reading can
push coverage above 100%. The percentage is null if there is no complete
period. `measurement_coverage.microphone` counts
successful and failed blocks after the baseline and reports the lowest
rate over complete accepted windows, or null without any. An observed reboot
marks coverage interrupted. These fields do not set additional verdicts.

Known sensor read/init SUBSYSTEM reasons corroborated by accepted v2 evidence
use the ledger's recovery/budget decision. Unmatched and contract/overflow
errors retain FAIL. Sensor first-wait windows take precedence over the common
sensor-sample startup deadline; independent HEALTH/BUILD/BOOT rules remain.
The profile rejects global `[cadence]` settings; effective intervals are explicit
per sensor. Delivery checks remain independent of local sensor measurements.


### Display recovery

On Insight the debug `[SUBSYSTEM]` records with `subsystem=display`
describe the following stages of one possible incident.

| Level | Reason | Evidence |
| --- | --- | --- |
| error | busy_timeout | A single BUSY wait exceeded 10 seconds, including during initialization or retry |
| error | epd_stuck | A failed refresh triggered a reset and full refresh retry |
| event | epd_retry_busy_released | BUSY was low at the end of the retry wait |
| error | epd_retry_timeout | The retry also timed out |

These are WARN reasons requiring visual review, including a retry seen
without its start. Counts are per reason. A later BUSY release cannot
clear a prior timeout or confirm the displayed image.

### SD UART diagnostics

In debug captures, `events.jsonl` records `sd_diagnostic` with a one-based
`line_number` in `serial.log`. The parser matches complete firmware lines.

| UART source | Action | Detail |
| --- | --- | --- |
| INFO `[SDCardLogger] Mounted at Hz` | `mount` | `frequency_hz` |
| INFO `[SDCardLogger] Remount:` | `remount` | `reason` for the attempt |
| DEBUG `[SDCardLogger] Logged to:` under `/sensors_data/<sensor>/YYYY-MM-DD.csv` | `csv_write` | `sensor` |
| `[W][sd_diskio.cpp:…] sdCommand()` CRC or token warning | `command_error` | `reason` of `crc` or `token` |

For `sdCommand()` the Arduino uptime field can contain leading spaces
(`[%6u]`), including `[ 99999]` just before `[100000]`.

`[SUBSYSTEM] error subsystem=sd` remains a single `subsystem_event` with
its own line number and existing severity. Only these events count toward
`sd_diagnostics.errors`. Several command warnings can precede one failure.
CSV contents and periodic write counters provide no sensor samples or extra
write events. The write message alone cannot prove durable storage.

The debug writer checks the returned byte count including CRLF. A short
header write stops the append with `csv_header_write_failed`. A short row
gives `csv_data_write_failed`. Both increment the CSV failure count and
`sd_errors`. Even a complete write can fail the separate readback check.

The exact debug line `[SUBSYSTEM] event subsystem=sd reason=csv_verified sensor=SCD4x`
is a positive subsystem event. The sensor identifier accepts 1–64 ASCII
letters, digits, underscores or hyphens. The firmware reopened the file and
matched the newly appended bytes. The event increments the corresponding
`sd_diagnostics.csv_verified` counter, without adding a warning, a measurement
or a second write. An error with `reason=csv_readback_failed` retains the SD
failure even if later rows match. The same applies to `csv_reopen_failed`
and `csv_header_read_failed` before an append. Malformed confirmations give
no credit.

An exact line such as `[64175] [INFO] [SD][DEV] csv write fails (+): 2`
adds the positive unsigned 32-bit delta to `sd_diagnostics.reported_write_failures`.
This periodic counter can overlap individual errors and its first interval
can include time before capture. Never add it to `errors`. A positive delta
alone triggers `HOLD / SD_WRITE_FAILURE_REPORTED` in acceptance modes.
It adds no write event, technical failure or sensor sample.

`summary.json` and `batch_summary.json` (per device) include `sd_diagnostics`.
An empty object means no matching evidence. After an SD subsystem error,
`csv_after_last_error` indicates whether a CSV write was reported later in
the same capture, in UART order. A mount alone does not qualify. These
diagnostics cannot establish continuous availability.

### BME680 gas measurements

The full Insight profile requires at least three fresh, valid gas readings.
Quick and production allow the initial wait described below.
Soak requires at least three new VOC calculations. An [activity profile](#acquisition-probes-and-limited-activity-profiles)
can only check the probe.

The firmware uses a relative MOS/ABC scale. `voc_ppb` is reported in ppb
and does not establish a laboratory TVOC concentration. The default integer
ranges are 0–10000 for `voc_ppb`, 0–100 for `voc_index`, 0–3 for `voc_level`
and 0–65535 for `voc_spikes_today`. Fractional and out-of-range values fail
range checks. A sampled `voc_level=-1` warns that a reading is unavailable.
It differs from a null estimate before the first calculation.

These four series need no variation once enough samples exist. A daily
count can saturate, survive reboot or decrease at the device's local day
boundary. The tester does not infer a day from host time or require a
monotonic count. Gas resistance and baseline in ohms retain their checks.

After the first acquisition, full debug snapshots include
`_observations.gas_reading`, for example
`{"status":176,"resistance":"40000","error":0,"voc":"updated"}`.
This object excludes probes. Environment and gas each take part once per
cycle. A successful gas channel requires both status bits 0x20 and 0x10,
driver error zero, and positive raw resistance matching the measured ohms.
The resistance, baseline and daily spike count advance with the gas channel.
Invalid gas leaves those measurements unchanged. An I²C read failure
affects both channels within the same failed cycle.

The three estimate fields `voc_ppb`, `voc_index` and `voc_level` advance
together on `updated`. With `warming` or `cooling`, they stay null with
sequence zero until first calculated. A later pause retains their previous
values and times in state `waiting`. Neither case creates a new VOC sample.
Count each observed cycle once within the capture, including failed gas
cycles as `unavailable`. In `measurement_coverage.gas_readings`, `valid`
counts fresh successful physical conversions. `updated`, `warming` and
`cooling` partition those successes. `initial_wait` counts only warming
and cooling cycles before the first estimate. Cached snapshots contribute
no additional readings.

In Insight quick and production with at least three valid readings and no unavailable
cycles, explicit initial waiting can yield cadence status `initial_wait` for
the three estimates. Their late start or short series alone does not trigger a
cadence or flatline warning. Missing intermediate data, later stale estimates,
invalid values and physical failures retain their checks. A gas recovery
streak counts timely resistance, baseline and spike counter updates
independently of the estimate.

### Acquisition probes and limited activity profiles

The optional known `_observations.probes` object declares acquisition-only
channels: exactly `gas` for BME680 or `main` for ICS43434. Other sensors cannot
claim this mode. Each declared channel remains `waiting/driver_unverified` with
zero measurement cycles/ok/failed and null, seq=0 measurement fields. This is
separate from measurement success and independent of the device's computed
API/uplink/SD values.

Each probe contains `attempts_total`, `transfers_total`, `activity_total`,
`last_attempt_ms`, `last_transfer_ms`, `last_activity_ms`, `result`, `error_code`,
`bytes_read`, `expected_bytes`, `signal_min`, `signal_max`, `gas_status`,
`gas_resistance`. Counters and clocks use the normal exact integer encoding;
event times are null before the event. Counters satisfy activity <= transfers
<= attempts and are cumulative across publications. Result is `never`,
`init_failed`, `read_failed`, `short_read`, `no_new_data`, `no_activity` or
`activity`. Details describe the latest attempt; cumulative times retain the
latest corresponding event. Probe changes without a new attempt, regressions,
inconsistent details and simultaneous measurement success in that channel fail
atomic validation. Probe channel declarations cannot change during capture.

Microphone evidence carries the raw I²S return code and byte count; a complete
block is 8192 bytes. Signal extrema are signed 24-bit samples before FFT and are
null on unsuccessful/incomplete transfers. Gas details are null without new
transferred data; otherwise gas_status is the raw 8-bit status and resistance
is the raw unsigned resistance. The heater-stable bit is 0x10 and gas-valid bit
is 0x20. Flags are recorded even when the reading is only activity evidence;
none of these probes advances gas/VOC/noise measurement identities.

The summary field `sensor_observations.gas_probe` reports physical evidence
for the current boot. Only the latest attempt of an increased attempt counter
is classifiable. The first snapshot is a baseline, repeated snapshots add
nothing, and skipped attempts increment `unseen`. Valid attempts require
`activity`, positive resistance, zero driver error and both bits (mask 0x30).
Other status bits are ignored. `invalid` counts reasons. Device times in ms
identify the latest valid and invalid attempts. A missed attempt, invalid
reading or interval of at least T+60 s resets the consecutive count.

The diagnostic status is `invalid` for a failed latest attempt, `stale`
when the last valid attempt is at least 2*T+300 s old including host tail,
or `valid_after_error` when valid readings resumed. Otherwise unseen attempts,
gaps between valid probes or age reaching T+60 s indicate `incomplete`.
Fewer than three valid attempts give `insufficient`. The remaining case is
`observed`. These are physical observations, independent of the technical
activity verdict and of the calibrated measurement checks.

A profile may explicitly set `observations.activity_only = ["BME680.gas"]`
or `["ICS43434.main"]`, or both when both channels are expected. Unique entries
and explicit effective settings for each selected sensor are required. Defaults
remain full acceptance. Device probes with no matching operator selection fail
full acceptance; a selected channel with missing probe evidence also fails.
No parser fallback or automatic downgrade is permitted.

The first receipt establishes each probe's activity baseline. A later increased
activity counter and successful latest attempt are required. Duplicate frames
or old activity alone do not pass. Limited success is always WARN with the
measurement-validity limitation. Latest failed/no-activity acquisition and stale
activity fail; thresholds are 300 s for I²S activity and 2*T+300 s for gas,
including host tail. The selected physical channels are excluded from
measurement presence/cadence; their null values never enter ranges/flatline.
Other channels, including BME680 environment, keep full acceptance rules.
Expected settings mismatch/change still stops capture with CLI 2.
