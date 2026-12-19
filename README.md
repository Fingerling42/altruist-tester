# Altruist Tester

Python burn-in tester for assembled Altruist devices.

The single-device workflow tests one device connected over USB-C serial to a
Linux host, Raspberry Pi, or development machine. Batch mode runs the same
single-device worker for several USB-connected devices at once. The tester
captures raw firmware logs, parses health, build, payload, upload, and sensor
observations, evaluates health rules, and writes machine-readable and
human-readable artifacts.

USB sensor acceptance runs target **debug firmware**. Detailed UART tags,
sensor JSON and diagnostic SD files require `ALTRUIST_BUILD_DEBUG`. Release
retains a bounded operational log for local web support and the webflasher USB
console: BUILD identity, LOG status and curated errors/events, without sensor
values, payloads, response bodies or credentials.

The release log UI offers named Off / Errors only / Events modes; higher
runtime log levels cannot enable debug output. Debug also has Detailed / Most
detailed and hides modes below its forced minimum. The active mode is highlighted,
without a duplicate numeric input. Live changes do not reboot. Save and restart
persists the current mode and deliberately reboots. Status snapshot preserves
the mode and is available explicitly even with automatic logs off.

Testing is a publication channel, not a debug profile. Operational support logs
do not satisfy the HEALTH/measurement requirements of the `log_contract` rule.
PASS on debug does not validate release. See the firmware [profile policy](../altruist-firmware/DIAGNOSTICS.md).

USB acceptance checks the firmware contract after the complete capture, before
sensor rules. A BUILD `profile=release` exits **2** (unsuitable configuration), with no sensor verdict.
Debug with missing signals remains **FAIL / exit 1**. Missing
BUILD does not imply release: normal strict rules and the existing missing-BUILD
warning apply. Missing profile metadata also warns; unknown explicit profiles
or conflicting BUILD identity fields exit 2. Stable/Testing never selects a
profile. Debug firmware repeats BUILD after periodic HEALTH, normally once
a minute. A first BUILD beyond the startup window retains the startup warning.
Repeated BUILD identifies the image even on late attachment. A missing BOOT
still leaves power-on unconfirmed. Prepare debug firmware before a new acceptance capture;
use the diagnostic procedures for release logging checks. Batch isolates workers,
continues other slots, and exits 2 if any worker has a configuration/serial error
(otherwise 1 for health FAIL, 0 without FAIL). A failed batch aggregate is an
execution result; consult each slot's worker error before diagnosing hardware.

Debug firmware emits a `[HEALTH]` runtime/link snapshot once per minute:

```text
[HEALTH] uptime=3600 boot=4 heap=219584 rssi=-62 tx=12 errors=0 wifi=1 wifi_errors=0 sensor_errors=0 sd_errors=0 reset_reason=power_on_reset reset_code=1 crash_valid=0 prev_uptime=0 prev_heap=0 last_section_id=0 last_section=Idle/MainLoop
```

The tester parses the base runtime fields even if reset context is absent, but
the UART log contract warns when neither `[BOOT]` nor `[HEALTH]` exposes
reset context.

For safe extraction, bounded UART capture and separate HTTP/reboot checks, see
[diagnostic procedures](docs/diagnostic-procedures.md).
When attaching to a running device, verify boot continuity across the port
open. The board and USB driver can affect the reset lines.

## Quick Start

Install dependencies:

```bash
uv sync
```

List detected USB serial ports:

```bash
uv run altruist-tester ports
```

When USB metadata is available, the command also prints the USB serial number
and normalized `device_id`. For ESP32-C6 Altruist devices this usually matches
the firmware `ChipId`/MAC without separators.

Run a short test using the only detected serial port:

```bash
uv run altruist-tester run --auto --duration 10m
```

Run against an explicit port:

```bash
uv run altruist-tester run --port /dev/ttyACM0 --duration 10m
```

To catch boot-time `[BOOT]` and `[BUILD]` lines, start the tester before
plugging in or powering the device:

```bash
uv run altruist-tester run --auto --wait-port --duration 24h \
  --config configs/urban.example.toml \
  --device-model urban
```

`--wait-port` waits up to 2 minutes by default. Change that with
`--wait-port-timeout`, for example `--wait-port-timeout 5m`.
Use `--wait-port --wait-port-timeout infinite` to wait without a deadline;
Ctrl+C cancels the wait. Capture duration starts after the port opens.

Use `--output-dir` to write artifacts somewhere other than `runs/`:

```bash
uv run altruist-tester run --auto --duration 24h --output-dir /data/altruist-runs
```

For a 24-hour Raspberry Pi burn-in run, use the operational
checklist in [docs/raspberry-pi-24h-runbook.md](docs/raspberry-pi-24h-runbook.md).
It covers serial-port selection, `tmux`, live checks, and post-run inspection.

## Acceptance modes

Choose the device profile separately from the capture stage. Modes are opt-in.
A duration alone runs the technical checks without an operator decision.

| Mode | Default | Allowed duration | Purpose |
| --- | --- | --- | --- |
| `quick` | 16m | 10–16 min | Screen an assembly or repair. Follow with production |
| `production` | 90m | 60–90 min | Check each unit before final preparation |
| `soak` | 24h | 24–72 h | Check stability of selected units |

```bash
uv run altruist-tester run --mode quick --port /dev/ttyACM0 \
  --device-model urban --expected-mac 01:02:03:04:05:06 \
  --config configs/urban.example.toml
```

Replace the example MAC and port. Use the actual model, a matching USB MAC
and an explicit profile with all standard sensor presets and UART v2 settings.
Insight requires gas enabled. Modes keep the configured physical measurement
intervals and error budgets. A short capture may have too few fresh readings to
establish cadence. The activity profiles can demonstrate gas or microphone
activity but cannot pass full measurement acceptance. Using a full profile on
firmware that reports only probes causes a technical FAIL. The operator sees
HOLD for the unsupported channel unless there is independent failure evidence.

Use `configs/urban.example.toml` when the debug firmware publishes paired
`noiseAvg` and `noiseMax` measurements in UART v2. Use the activity profile
only for an explicit probe-only channel. A full measurement capture can
verify dBA values, signal timing and failed blocks. This is the default
production microphone check.

For activity plus sound, add `--sound-rise-db DB` to `run` or `batch` in
production. Choose the minimum rise in dB for the stand. The tester prints a
four-minute UTC slot for a shared external speaker. The operator plays the
sound. Use `--sound-start` with an ISO timestamp and offset to schedule it
explicitly. Each Urban gets a separate `measurement_coverage.sound` result.
Insight slots are unaffected. See the [stand procedure](docs/raspberry-pi-24h-runbook.md#urban-sound-check)
for timing, evidence limits and calibration.

Use `configs/insight.example.toml` for full BME680 measurements.
For Insight production, require at least three fresh, valid gas readings
with positive resistance, both validity and heater flags, and no driver
error. Check `measurement_coverage.gas_readings.valid` alongside `updated`,
the number of new VOC estimates. Initial warmup or cooling can span the
entire production window. The report marks affected estimates as
`initial_wait`. A late first estimate alone cannot block production.
Physical timing, range checks, subsequent gaps and sensor errors still apply.

Quick and soak retain the requirement for three new VOC calculations.
For a separate VOC check after a relevant firmware change or a new sensor
lot, run one Insight with `--mode soak --duration 48h`. Production can
continue in parallel. Inspect the first calculation and continuity of
subsequent estimates. The test does not certify chemical accuracy.

On Insight, a display BUSY timeout requires visual review. A failed
full-refresh retry remains visible even if a later retry releases BUSY.
Check the panel against fresh readings before closing the hold.

All acceptance modes require a BUILD commit with 7–40 hexadecimal digits
for PASS. A missing or malformed revision appears as unknown in history.
Start production with `--wait-port` before applying power. A production PASS
requires a stable or testing debug BUILD and `startup.status = power_on`.
The tester matches the one-time BOOT to HEALTH by boot counter, reset reason,
reset code and uptime. USB and software resets do not demonstrate power-on.
Repeating a consistent BUILD via status can identify the firmware but cannot
recover missing startup evidence. An otherwise clean capture without power-on
evidence requires a repeat. Quick and soak also report the startup evidence.

With debug HEALTH device timestamps, check `startup.host_minus_device_s` in
run and batch summaries when investigating network failures. Whole-second
differences include buffering and transfer time. They never affect the verdict.

Read `measurement_coverage` in the run and batch summaries. For each slow
metric the report compares fresh capture readings with the number of complete
configured periods in the requested duration (17/18 is 94.4%). This is a
nominal reference, so an early first reading can produce over 100%. There
is no additional percentage threshold. For the microphone, inspect valid
and failed blocks after baseline, complete 300 s windows and their lowest
rate. A partial window has no confirmed rate. See `gas_probe` in the batch
entry for the separate physical check on Insight.

After failed cycles during capture, inspect `measurement_coverage.recovery`
by channel. The report lists device times in milliseconds, distinct failure
reasons, failures missing from the journal and the latest run of timely slow
readings. In production, one recorded slow-sensor cycle with confirmed
recovery and at least three consecutive timely readings on each affected
channel can qualify for RETEST (`SENSOR_RECOVERY_RETEST`). All other checks
must pass. The technical WARN and all findings remain in the capture.
`acceptance.sensor_incident` identifies the cycle, time, channels and reason.

Use `batch-generate --mode production` to write the stage into a new TOML,
or set `mode = "production"` under `[batch]`. Each slot requires a model,
profile and expected MAC. Without a duration the mode supplies its default.
`batch --config FILE --mode MODE` accepts a compatible duration in FILE and
rejects a conflicting mode. Use `--dry-run` before connecting a batch.
Explicit port lists lack the required identity information.

To repeat a single slot use `batch --config FILE --previous-batch DIR
--retry-slot SLOT`. Keep the same mode, slot, model and MAC. Match the
duration except for `SENSOR_RECOVERY_RETEST`, which requires 90 minutes
even after a shorter production capture.
The current config supplies the port and profile. A new complete capture starts
in a separate directory. Its batch report and summary link to the previous
batch via `previous_batch`. A clean linked production repeat from power-on
closes that single incident with `PASS / SENSOR_RECOVERY_CLEARED` in the
batch. Check the [repeat procedure](docs/raspberry-pi-24h-runbook.md#repeating-a-recovered-sensor-cycle)
before acting on the result. A standalone run cannot establish this link.

Find every recorded acceptance attempt for a label in one output directory.

```bash
uv run altruist-tester history --mac 01:02:03:04:05:06 --runs-dir runs
```

The read-only search lists standalone runs and batch slots in start order.
It reads immediate child summaries, skipping nested workers and runs without
a mode. It displays the technical verdict, operator action, reason and the
summary path. Review conflicts under both the expected and observed MAC.
INCOMPLETE means there is no final summary. Missing or damaged entries
produce a warning and exit 2 alongside any readable results. Exit 0 means
the search completed, including an empty search. The original decision
remains in history even when a later repeat closes the incident.

Run `uv run altruist-tester history --runs-dir runs` without a MAC for
group counts. Use a single archive with one copy per capture. The first
result is the earliest recorded per expected MAC within each model and
mode. All expected MACs in readable records enter the denominator, including
conflicts and incomplete attempts. A repeat with a missing original cannot
count as first PASS. The BUILD breakdown counts attempts by last reported
firmware commit, including unknown builds. USB groups count distinct expected
MACs and attempt outcomes for each recorded Linux `/dev/serial/by-path` name.
Use one stand with a fixed hub layout per archive. Missing paths are counted
separately. A tty name or device serial cannot identify a socket.
Planned slot minutes sum requested
windows across devices, including interrupted attempts. They do not measure
elapsed time. These counts describe the selected records only. They cannot
establish shipment, return or hardware defect rates.

Compare similar events across slots in one completed batch with
`uv run altruist-tester batch-review runs/batch_ID`. This offline command
reads the batch summary and each worker's `events.jsonl`. It prints the
nearest pair of host receipt times per signal, with UTC timestamps and a
delta. It leaves all verdicts and files unchanged. See the
[event comparison procedure](docs/raspberry-pi-24h-runbook.md#checking-network-results).

To compare environmental readings add `--peer SLOT` for each comparable
unit and `--warmup DURATION` for the time to exclude from each capture.
Select the same enclosure, hardware revision, settings and conditions.
The [peer procedure](docs/raspberry-pi-24h-runbook.md#comparing-units)
shows per-unit medians and, for three or more units, differences at
matched measurement times. It highlights a unit consistently farthest
from the group median for a position swap. This has no effect on acceptance.

Read the technical verdict and the operator decision together. The original
findings and exit codes remain in effect. A transport problem can produce
technical FAIL with a request to repeat that slot. A WARN can still block it.

| Decision | Operator action |
| --- | --- |
| PASS | The capture stage passed. Complete any remaining stages and final release checks |
| RETEST | Resolve missing evidence or interrupted capture, then start a fresh run for this unit |
| HOLD | Check identity, firmware, limited coverage or unresolved warnings before proceeding |
| FAIL | Isolate the device and investigate a confirmed failed criterion. Preserve the evidence |

A conflicting identity takes precedence over attributing a fault to a unit.
Independent evidence such as panic, repeated sensor read failures or SD errors
survives UART damage. An interrupted read returns 2, retains confirmed findings
and reports no full-window verdict. A received non-debug BUILD stops the slot
early in acceptance modes. No warning currently authorizes automatic acceptance.
A mode never authorizes shipment or clears an earlier failure. Check the final
release image, retained settings, required controls, connectivity and, where
applicable, actual SD contents separately.

Run and batch summaries record `mode`. Final per-device `acceptance` contains
`mode`, `decision`, `reason`, `action` and `shipment_authorized` (always false).
The text report shows coverage and fresh cadence counts before detailed evidence.
The batch adds `acceptance_counts` separately from technical verdict counts.
Configuration errors before artifact creation return 2 without a device result.
In acceptance modes a missing explicit port, including a `--wait-port`
timeout, records RETEST with `missing_serial_port` and exits 2. The expected
MAC is retained. The name of an absent port cannot establish an observed ID.
For a Map HOLD, check the selected route and the evidence missing from
the report. Datalog RPC error codes are diagnostic, including code 1010.
Use the [stand procedure](docs/raspberry-pi-24h-runbook.md#acceptance-on-the-stand)
and keep a separate [unit acceptance record](docs/unit-acceptance.md)
with the label, attempts, manual checks and final release evidence.

## Device Profiles

Use a profile when testing a known Altruist build. Profiles define expected
sensors and rule thresholds.

Urban:

```bash
uv run altruist-tester run --auto --duration 24h \
  --config configs/urban.example.toml \
  --device-model urban
```

The Urban profile expects:

- `bme280`: temperature, humidity, pressure;
- `sds`: PM10 and PM2.5;
- `ics-43434`: average and max noise.

Insight:

```bash
uv run altruist-tester run --auto --duration 24h \
  --config configs/insight.example.toml \
  --device-model insight
```

The Insight profile expects:

- `scd41`: CO2, temperature, humidity;
- `bme680`: temperature, humidity, pressure.

The firmware currently prints the SCD sensor as `SCD4x`; the tester accepts
`scd41`, `scd40`, and `scd4x` as the same expected sensor preset.

Physical sensor presence checks require every preset metric from that sensor's
own JSON object (with sensor/metric aliases normalized). For example, SCD4x
temperature/humidity and imported `altruist_urban` pressure cannot confirm BME680;
imported or aggregated readings cannot confirm Urban BME280. Missing pairs fail
acceptance and appear as `missing_sensor_metrics` in `sensor_presence` and in
the report message. `missing_metrics` lists globally absent metric names;
`missing_sensor_metrics` lists every unconfirmed physical sensor/metric pair.
Versioned `_observations` records are the only acceptance measurement source.
Explicit `expect.metrics` alone accepts measurements from any physical sensor;
an empty expectation set warns. Source labels do not prove hardware initialization.
Freshness and deduplication are checked separately.

For ad-hoc checks, pass expectations directly:

```bash
uv run altruist-tester run --auto --duration 10m \
  --expect-sensor bme280 \
  --expect-sensor sds \
  --expect-sensor ics-43434
```

You can also require individual metrics:

```bash
uv run altruist-tester run --auto --duration 10m \
  --expect-metric temperature \
  --expect-metric humidity \
  --expect-metric pressure
```

`--expect-sensor` and `--expect-metric` can be repeated and can be combined with
`--config`. CLI expectations are added to expectations from the config file.

`--device-model` is an explicit hint for model-specific checks, for example
Urban particulate-matter warnings. Profiles define expected sensors and
thresholds; the model hint says which physical Altruist variant is under test.

If no expectations are configured, the run can still complete, but
`summary.json` records a warning because the tester cannot know which sensor
metrics are mandatory for that device.

## Device Identity

The tester records device identity even for a single-device run. It uses several
sources when available:

- USB metadata from pyserial, especially the USB serial number;
- `/dev/serial/by-id/...` names, which often include the ESP MAC;
- firmware serial lines such as `ChipId: ...`;
- JSON payload lines with `sensor_id`, when they appear in UART logs.

The final `summary.json` contains a `device_identity` object with the normalized
`device_id`, colon-formatted `mac`, source values, stable `by-id`/`by-path`
links, and any conflicts between sources. `report.txt` includes the same
identity in a compact `Device` section.

For multi-device stands, use `/dev/serial/by-path/...` for physical slot mapping
and let the tester derive the device identity from USB metadata and firmware
logs. Manual MAC lists should be a fallback, not the main workflow.

## Health Checks

The tester evaluates all health checks through one rules engine. The final
verdict is written as:

- `PASS_CANDIDATE`: no warnings or failures;
- `WARN`: diagnostics need attention, but the command exits successfully;
- `FAIL`: one or more checks failed, and the command exits with code `1`.

Presence:

- checks that all expected metrics were observed at least once;
- normalizes firmware aliases for presence checks, for example `P1` as `pm10`,
  `P2` as `pm25`, `noiseAvg` as `noise_avg`, and `noiseMax` as `noise_max`.

Sensor ranges:

- checks parsed values against sane default or configured ranges;
- normalizes pressure emitted as `Pa` or Pa-like `hPa` into `hPa` before range
  checks.

Flatline detection:

- checks each `(sensor, metric)` series for enough value variation;
- short or inconclusive flatlines are warnings;
- flatlines lasting `flatline.fail_after` fail the run (selected all-zero
  environmental metrics warn);
- BME680 `voc_index`, `voc_level`, and `voc_spikes_today` do not require
  variation; their validity is checked by sensor ranges.

Update cadence:

- uses each sensor's explicit UART v2 profile interval T;
- slow BME/SCD/SDS measurements warn at gaps/ages >=T+60 seconds and fail at
  >=2T+300 seconds; first success warns at >=T+60 and fails at >=T+300;
- requires three distinct successful measurements per mandatory slow metric;
  one or two give coverage WARN, while explicit failures retain their severity;
- checks microphone blocks over complete 300-second active windows and checks
  audio gaps independently of average frequency.

Runtime counters:

- checks that parsed health/runtime uptime does not decrease;
- checks that the boot counter does not increase during the run;
- records an initial boot counter greater than `1`, but does not fail the run
  for that alone.

Serial silence:

- warns when serial output is silent for too long;
- fails when silence reaches the configured failure threshold;
- reports a dedicated finding when no serial lines appear at all.

Keyword alerts:

- watches raw serial lines for panic, watchdog, brownout, unexpected restart,
  CPU lock-up, power glitch, eFuse error, assertion, stack, heap, and access
  fault patterns;
- excludes only the two exact EPD maintenance messages documented in the
  [keyword contract](docs/sensor-log-patterns.md#runtime-keyword-alerts);
- includes real runtime keyword failures in summary/report findings and the
  final FAIL verdict (CLI exit 1), while preserving raw UART.

Map health GET probes select a server and do not count as upload attempts or
failures. `health_checks` and `health_check_reasons` preserve them separately
in summaries and reports. Local failures before a POST attempt cannot confirm it.
See the [health-probe and upload classification](docs/sensor-log-patterns.md#map-server-selection-and-upload-outcomes).

Upload delivery:

- parses stable `[CONNECTIVITY]` upload attempts, successes, failures, targets,
  and failure reasons;
- parses stable `[DATALOG]` upload attempts, successes, failures, payload
  metadata, response lengths, and local formatting/encryption failure reasons;
- evaluates the selected Map route separately from aggregate diagnostic counts.
  The Urban and Insight examples use optional Legacy. Set the route and mode
  for each device profile before starting the batch.

Payload observations:

- parses stable `[PAYLOAD]` lines with `channel`, `encoding`, `encrypted`,
  `payload_len` metadata;
- records transport metadata without sensor measurement values.

Sensor measurements:

- require debug UART snapshots with `_observations` version 2;
- use successful measurement identity/time for freshness and deduplication;
- ignore ordinary sensor JSON and PAYLOAD samples during acceptance;
- fail with `SENSOR_OBSERVATION_MISSING` if the versioned stream is absent.

Full sensor JSON remains available to diagnostic extraction; see
[freshness and deduplication](#measurement-freshness-and-deduplication).

C6 Map defaults prefer protobuf using a built-in endpoint when the
custom URL is empty. A successful protobuf POST skips legacy JSON formatting
and its `[PAYLOAD]` metadata output, even with both Map toggles enabled.
Datalog observations depend on the configured route; local sensor UART
measurements require debug firmware. A release run with BUILD but
without readable measurements exits 2 as an unsuitable USB acceptance
configuration. `[PROTO]` is envelope-construction metadata and cannot substitute
for readings.

Read `map_sends` in run and batch reports for separate CPS and legacy
attempts, HTTP codes and the final outcome per observed sequence. A failed
CPS attempt followed by a successful legacy POST counts as a fallback success.
Only the Legacy check can use that fallback. Untagged events cannot
identify the route. Datalog has separate counters. Cloud HTTP `202` confirms
ingress after Kafka acknowledgment. Check final storage and map visibility
independently. C3 uses legacy uplink only.

Insight BME680 JSON includes `voc_ppb`, VOC index, level, daily spike count,
and gas resistance/baseline. Numeric values are preserved, while text
`voc_phrase` is ignored. VOC is a qualitative device-relative indicator, not calibrated
laboratory TVOC. The firmware uses a relative MOS/ABC scale:
`voc_ppb` is an integer 0–10000 with JSON unit `ppb`; index/level are derived
from that scale.

- `voc_ppb`: integer 0–10000; `voc_index`: integer 0–100; `voc_level`: integer
  0–3; `voc_spikes_today`: integer 0–65535. Out-of-range or fractional values fail range checks with
  the default profile. Range bounds can be overridden through `sensor_ranges`.
- Constant zero or nonzero values in these four BME680 series pass flatline
  checks once enough samples are present. Pollution events are not required.
- Zero values are valid. UART snapshots cannot establish ABC baseline readiness
  or warmup completion because capture may start late or miss readings.
- `voc_level=-1` means unavailable VOC. A sampled -1 produces a range WARN,
  even if later readings recover. During initial wait, full measurements
  have null estimates until the first calculation.
- The daily counter can remain unchanged, saturate, increase, or decrease.
  Firmware resets it by its local calendar date and persists it on SPIFFS;
  a reboot may restore it. The tester does not enforce monotonicity or infer
  day boundaries from the host clock. Reboots still fail runtime checks.
- `gas_resistance` and `gas_baseline` remain diagnostic values in Ohm under
  existing range/flatline/cadence rules; they do not prove calibrated VOC
  concentration. Other measurements and cadence rules are unchanged.

This applies to observed JSON samples. The release driver does not
print those snapshots; the policy does not add a release measurement source
or make VOC fields mandatory in the Insight presence preset.

Debug UART log contract (`log_contract`):

- verifies that firmware logs contain enough stable, machine-readable telemetry
  for acceptance testing;
- fails when `[HEALTH]` runtime/link telemetry or sensor measurements from
  `_observations` v2 are missing;
- warns when boot/reset context is missing from `[BOOT]` or `[HEALTH]`;
- warns when `[BUILD]` firmware identity is missing;
- records firmware `channel` and `profile` as context, without treating
  Testing as a debug mode;
- checks aggregate upload telemetry only for diagnostic channel thresholds.
  Route evidence is evaluated separately in `upload_health`.

## Run Artifacts

Each run creates a directory under `runs/` by default:

```text
runs/<timestamp>_<port>/
  serial.log
  events.jsonl
  samples.jsonl
  summary.json
  report.txt
```

- `serial.log` is the raw UART capture. Keep it as the source of truth when
firmware output or parsers need investigation.

- `summary.json` is the main machine-readable result. It contains the verdict,
top-level findings, counters, and per-rule sections:
  - `rules`;
  - `sensor_presence`;
  - `sensor_ranges`;
  - `sensor_flatlines`;
  - `sensor_cadence`;
  - `runtime_counters`;
  - `serial_silence`;
  - `log_contract`;
  - `subsystem_health`;
  - `upload_health`;
  - `device_identity`.

- `report.txt` is the human-readable run report for quick inspection over SSH or
for pasting into an issue or chat.

- `samples.jsonl` contains parsed sensor samples with tester-side timestamps. It
is useful for graphs, cadence analysis, flatline debugging, and parser checks.

- `events.jsonl` contains chronological tester milestones, parsed health
observations, build metadata, payload observations, keyword alerts, upload
observations, and identity observations. The event type `dev_metrics` and summary
keys `dev_metrics_*` / `last_dev_metrics` refer to parsed `[HEALTH]` records.
HEALTH fields follow the
[health contract](docs/sensor-log-patterns.md#health-contract); device model
belongs to build/identity observations.

While a run is active, the CLI prints live progress with elapsed time, serial
line and byte counters, current serial silence, parsed `[HEALTH]` record count
(`health`), parsed sensor samples, and keyword alert count. HEALTH reports
runtime/link observations; it does not establish sensor validity or IP readiness.

## Config Files

`--config` loads a TOML tester profile. Supported sections:

- `[expect]` for required `sensors` and `metrics`;
- `[sensor_ranges.<metric>]` for sane min/max values;
- `[range_checks]` for unknown metric behavior;
- `[flatline]` for stuck-value thresholds;
- `[observations.settings.SENSOR]` for effective per-sensor firmware intervals;
- `[serial]` for serial silence thresholds;
- `[log_contract]` for debug UART acceptance signal checks;
- `[uploads]` for the selected Map route and check mode.

Upload success-rate thresholds and sensor range bounds must be finite
numbers. Omit an unused bound for a custom metric.

Durations in config files use the same format as CLI durations: `30s`, `10m`,
`2h`, or raw seconds as a positive integer.

Example:

```toml
[expect]
sensors = ["bme280", "sds", "ics-43434"]
metrics = []

[flatline]
window = "30m"
fail_after = "1h"
min_distinct_values = 2

[serial]
silence_warn_after = "2m"
silence_fail_after = "10m"

[log_contract]
startup_window = "10m"

[uploads]
route = "legacy"  # legacy | cps
mode = "optional" # required | optional | disabled
```

Select one route per profile. This setting only evaluates the UART evidence.
Configure sending on the device separately. Omitting `[uploads]` disables
the check. When choosing a route, set both keys.

| Route | Minimum evidence during the capture |
| --- | --- |
| `legacy` (JSON/CSV) | One unambiguous `route=legacy` POST attempt. No successful response, RWS membership or subscription is required. |
| `cps` (protobuf) | One matching CPS attempt and CPS success on the same sequence, HTTP 200–208. A successful Legacy fallback cannot satisfy CPS. |

`required` without evidence produces a technical FAIL (exit 1) and normally
HOLD for the operator. `optional` records `unconfirmed` without adding a warning
or blocking acceptance. `disabled` retains diagnostics. Independent findings
still apply. Datalog has no effect on acceptance.

Inspect `upload_health.map_check` in the run summary and `devices[].map_check`
in the batch summary for the route, mode, evidence count, status and reason.
`map_sends` shows attempts, failures, matched HTTP successes, fallback and
ambiguous sequences. A successful HTTP response alone cannot establish
map visibility or blockchain inclusion.

For diagnostic captures without an acceptance mode, aggregate `connectivity`
and `datalog` checks with per-channel thresholds are available separately.
Do not combine those keys with `route` or `mode`. For quick, production and
soak replace the entire diagnostic uploads section, including threshold
tables, with the two keys above. Enabled aggregate checks cause a
configuration error before opening the serial port.

## Batch Config

`configs/batch.usb.example.toml` describes several USB-connected devices for a
batch run. The format is intentionally separate from the single-device tester
profile: the batch config maps physical USB slots to ports, models, and
profiles, while `configs/urban.example.toml` and
`configs/insight.example.toml` keep the actual health rules for each device
type.

For a Raspberry Pi stand with several devices, use a powered USB hub, USB-C
data cables, and visible labels for every physical hub port. Prefer
`/dev/serial/by-path/...` in the batch config because it follows the physical
hub port. `/dev/serial/by-id/...` is useful for identifying a concrete device
and is recorded in reports, but it is less convenient for saying "slot 3 on the
hub". See `docs/raspberry-pi-24h-runbook.md` for the full Pi + USB hub setup.

Example:

```toml
[batch]
duration = "24h"
baud = 115200
output_dir = "runs"
wait_port = true
wait_port_timeout = "5m"

[[devices]]
slot = "slot-01"
model = "urban"
port = "/dev/serial/by-path/pci-0000:00:14.0-usb-0:1.2:1.0"
config = "urban.example.toml"

[[devices]]
slot = "slot-02"
model = "insight"
port = "/dev/serial/by-path/pci-0000:00:14.0-usb-0:1.1:1.0"
config = "insight.example.toml"
```

Relative device `config` paths are resolved from the directory that contains the
batch TOML file. For mixed batches, such as Urban and Insight devices connected
to the same Raspberry Pi, set `config` explicitly for every device. The shared
`[batch].device_config` field is only a fallback for homogeneous batches where
all slots use the same tester profile.

Batch config validation rejects:

- empty slots or colliding directory names, including `rack / 1` and `rack-1`,
- duplicate `port` values or paths resolving to the same port;
- invalid or duplicate `expected_mac` values;
- missing referenced tester profile files;
- devices without an effective profile config;
- unknown `model` values;
- mixed Urban and Insight batches that rely on one shared
  `[batch].device_config`.

Generate a batch directly on the test host (locally or over SSH), reusing the
existing Urban and Insight profiles:

```bash
uv run altruist-tester batch-generate --output batch.toml \
  --output-dir /home/pi/altruist-runs --baud 115200 \
  --urban-profile configs/urban.example.toml \
  --insight-profile configs/insight.example.toml \
  --urban-mac 10:51:DB:01:0D:54 \
  --insight-mac 10:51:DB:01:0C:70
```

Repeat `--urban-mac` and `--insight-mac` for more devices; omit a model and its
profile when that model is absent. MACs accept colon, hyphen, or 12-hex forms.
Slots are reproducible names based on model and MAC, sorted within each model.
Connected devices are matched against USB serial/by-id metadata, with an error
for missing or ambiguous matches. Profiles are validated, and their paths are
written relative to the generated TOML. Existing output files are never replaced.
The destination directory must already exist. `batch-generate --dry-run` prints
the proposed TOML without writing it; generation never opens serial ports.

`--output` selects the new TOML file. `--output-dir` selects the directory for
the entire batch, including batch reports, worker logs, and per-device evidence;
it defaults to `runs`. `--baud` sets the serial rate for every slot and must be
a positive integer (default `115200`). Both values are always written into
`[batch]`, including defaults. Relative `output_dir` paths are interpreted from
the working directory when `batch` is launched, while relative profile paths
are interpreted from the TOML directory. Use an absolute `--output-dir` when
launching from different directories. Generation and preview do not create the
artifact directory; `batch --config batch.toml --dry-run` shows the loaded values.

For devices that are not yet connected, explicitly provide the expected path
format for your stand, for example:

```bash
uv run altruist-tester batch-generate --output batch.toml \
  --urban-profile configs/urban.example.toml \
  --urban-mac 10:51:DB:01:0D:54 \
  --port-template '/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_{mac}-if00' \
  --dry-run
```

This is an example for one USB interface, not an automatic MAC-to-port rule.
Check the actual `ports` output and `/dev/serial/by-id` entries on your host first.
Templates support `{mac}` (uppercase with colons), `{mac_lower}`, `{id}` (12
uppercase hex digits), and `{id_lower}`. Pending paths are marked `UNVERIFIED`
in generated TOML comments and preview. Remove `--dry-run` to save the file.
See [configs/batch.mac.example.toml](configs/batch.mac.example.toml).

Generated slots include `expected_mac`. The worker requires matching USB serial
metadata before and immediately after opening the port; a missing or different
USB MAC exits with code `2`. If later `ChipId`/`sensor_id` identifies another
device, capture stops with code `2`, preserving the UART received so far.
With an expected MAC, dry-run and capture never derive an observed USB ID
from the port name. The summary retains the USB identity checked on opening.
A conflicting UART ID leaves the resolved ID empty. Both source IDs stay in
the conflict list and either MAC can find the attempt in history.
USB bridges whose serial
number is not the device MAC cannot use this check; existing manual TOML and
`by-path` workflows without `expected_mac` retain their behavior. This validates
initial identity and subsequent observed UART IDs; reconnect/resume is separate
future work. The single-device equivalent is `run --expected-mac <MAC>`.

To require an expected MAC for every slot, opt in when previewing or running:

```bash
uv run altruist-tester batch --config batch.toml --require-expected-mac --dry-run
uv run altruist-tester batch --config batch.toml --require-expected-mac
```

If any slot lacks `expected_mac`, the command exits with code `2` and lists all
such slots in configuration order before USB discovery, worker startup, or
creation of batch artifacts. Dry-run validates the declared expectations even
when devices are absent; it does not verify a physical USB match. Real workers
still perform the USB/UART checks above. Explicit `batch --port` mode has no
per-slot expected MACs, so this flag requires a TOML batch config. Without the
flag, manual configurations and explicit port mode retain their behavior.

Preview a batch setup before running real burn-in tests:

```bash
uv run altruist-tester batch --config configs/batch.usb.example.toml --dry-run
```

Dry-run validates the config and prints the duration, output directory, slots,
ports, models, effective tester profiles, port presence, and USB identity when
metadata is available. It does not open serial ports and does not create run
artifacts.

Run the batch:

```bash
uv run altruist-tester batch --config configs/batch.usb.example.toml
```

With `wait_port = true`, each worker waits for its configured port before
opening UART. This lets you start the batch first, then plug in or power
devices. Early `[BOOT]` and `[BUILD]` lines can still be missed before the host
opens the port. The same behavior
can be enabled from CLI:

```bash
uv run altruist-tester batch --config configs/batch.usb.example.toml \
  --wait-port --wait-port-timeout 5m
```

To connect expected devices at any pace, explicitly request unlimited waiting:

```bash
uv run altruist-tester batch --config batch.toml \
  --wait-port --wait-port-timeout infinite
```

The TOML equivalent is `wait_port = true` and `wait_port_timeout = "infinite"`.
The default timeout remains two minutes; existing finite settings are unchanged.
Each slot starts its full capture duration independently after opening its port.
Absent slots remain in `WAIT_PORT`; unrelated devices are never added. The batch
remains unfinished while any expected device is absent. Ctrl+C/SIGTERM stops
waiting and capturing workers; results of already completed workers are retained.
Interrupted captures keep their raw files but are not resumed or reported as a
completed full-duration run. No reset or Wi-Fi preparation phase is performed by
this workflow yet; capture begins immediately on opening the port.

For a quick homogeneous batch, pass ports explicitly and use one shared tester
profile:

```bash
uv run altruist-tester batch \
  --port /dev/serial/by-path/pci-0000:00:14.0-usb-0:1.1:1.0 \
  --port /dev/serial/by-path/pci-0000:00:14.0-usb-0:1.2:1.0 \
  --duration 2h \
  --device-config configs/urban.example.toml \
  --wait-port
```

Explicit port mode generates slot names as `device-01`, `device-02`, and so on.
Use TOML config for mixed Urban and Insight batches where devices need different
profiles.

USB metadata does not tell the tester whether a device is Urban or Insight.
For mixed batches, set `model` and `config` for every slot explicitly. The
identity fields answer which concrete device was connected; the profile answers
how that device was tested.

The batch runner starts one `altruist-tester run` subprocess per device and
waits for all workers to finish. Each batch run creates a top-level directory
that separates batch files from per-device worker output:

```text
runs/batch_<timestamp>/
  batch_summary.json
  batch_report.txt
  devices/
    slot-01/
      worker.stdout.log
      worker.stderr.log
      worker.progress.json
    slot-02/
      worker.stdout.log
      worker.stderr.log
      worker.progress.json
```

Each slot directory is reserved as the output directory for its single-device
worker. The worker will then create the usual `serial.log`, `events.jsonl`,
`samples.jsonl`, `summary.json`, and `report.txt` inside that slot-specific
area. After every worker has finished, batch exits `2` for configuration/serial or
worker-start errors, otherwise `1` for health-check failures, or `0` without
failures.

In an interactive TTY (including SSH/tmux), batch uses an updating terminal
screen with total elapsed time, worker counts and a compact table of slots.
Devices occupy consecutive rows with aligned status/metric columns. In narrow
terminals, columns split into groups that repeat the slot name and state.
States, errors and telemetry/Wi-Fi observations use color; set `NO_COLOR=1`
to disable colors. Colors indicate activity/observations, not acceptance verdicts.
It refreshes about once a second and restores the screen/cursor on completion
or interruption. Tables adapt to terminal size; a clipping notice asks you to
enlarge a small terminal. On exit, a compact results table replaces the live
status. In acceptance modes, read DECISION first. Each slot shows the exit
code, technical result, full reason and next action. Final colors follow
the decision, so a technical pass requiring RETEST stays yellow. Technical
failure counts include setup and capture errors. Outside acceptance modes,
the table shows verdict, worker exit code and short finding codes/error reason.
Final rows retain configuration order, regardless of worker completion order.
Serial errors show the cause first; the full port/message remains in reports.
Finished slots show `—` for STATUS AGE, since their snapshots are no longer live.
WARN remains visible even when the worker exits with code 0. Infrastructure
failures are labeled ERROR and cancelled workers INTERRUPTED. Long worker errors
are abbreviated outside acceptance modes. `Report:` points to the full batch report and `Artifacts:`
to the batch directory. Startup lines show slot names; full worker commands
remain in `batch_summary.json`. `TERM=dumb` and redirected output use ordinary sequential
lines without screen control codes: periodic counters about every ten seconds,
with state changes, first bytes and first telemetry polled every second and
printed when the next snapshot makes them visible.
`WAIT_PORT` shows elapsed wait and remaining time, or `unlimited`. `OPENING`
identifies the port-opening phase; `CAPTURE open=yes` confirms that it opened,
then shows that slot's elapsed capture/percentage, byte count, first-byte receipt,
UART silence, parsed telemetry presence, HEALTH/sample counts, and the last
Wi-Fi state from HEALTH with its age. Before HEALTH, Wi-Fi is `unknown`;
`wifi=OK` means the last HEALTH reported an associated station, not verified
IP readiness, sustained stability, or delivery. UART silence does not diagnose
AP mode or Wi-Fi failure. Worker exit codes and error diagnostics appear on the
parent CLI without opening report files.

There is no overall time percentage: late devices receive their own full
capture window. Workers publish bounded, atomically replaced
`worker.progress.json` snapshots independently of stdout buffering. The parent
reads these snapshots, not raw UART. `status_age` shows snapshot age; missing or
invalid status is explicit. Snapshots are operator progress, not acceptance
evidence or resumable checkpoints. `serial.log` and existing run artifacts
remain the evidence used for verdicts.

If the batch command receives Ctrl+C or SIGTERM, it asks running workers to
terminate, waits briefly, kills any remaining workers, and writes
`batch_summary.json`/`batch_report.txt` with status `interrupted`. Summaries
from devices that already finished are still included when available.

`batch_report.txt` includes each worker's exit code, failure kind and available
error reason, including expected/observed USB MAC on identity mismatch. The
same `worker_returncode` and `worker_error` fields appear in `devices` and
`device_results` in `batch_summary.json`. Infrastructure diagnostics use the
failed run summary's message, falling back to an ERROR snapshot or the last
4096 bytes of worker stderr when no usable summary is available. A worker
that cannot start retains its launch error. Full stdout/stderr logs remain in
the slot directory. These diagnostics do not change device health verdicts.

Worker failures are recorded per slot in `batch_summary.json`:

- exit code `1` is treated as a device health-check failure;
- exit code `2` is treated as an infrastructure or config failure, for example
  a missing or unopenable serial port;
- worker start errors are recorded for that slot and do not stop the remaining
  slots.

After workers finish, the batch runner reads each per-device `summary.json` and
adds `device_results` to `batch_summary.json`. These results include the slot,
model, port, profile, run directory, full device identity, status, verdict,
finding count, failed checks, upload health, and sensor presence summary. The
compact top-level device list also includes `device_id`, `mac`, `usb_serial`,
`by_id`, `by_path`, and identity conflicts when the worker observed them. Batch
logic does not parse raw serial logs.

`batch_summary.json` also contains a top-level batch `verdict` and device
counters: `devices_total`, `devices_passed`, `devices_warned`, and
`devices_failed`. A batch verdict is `FAIL` when any device fails or a worker
cannot provide a valid summary, `WARN` when at least one device warns and none
fail, and `PASS_CANDIDATE` only when all devices pass.
Each slot counts once. A failed worker with a saved warning counts as failed.
If a worker exits 0 but its summary is missing, unreadable or has no valid
final status and verdict, the batch exits 2. This also applies to a missing
or inconsistent acceptance decision in a mode, including a reported PASS
with conflicting identity or unknown revision. Inspect `summary_error` and
resolve any identity conflict before repeating the slot.

`batch_report.txt` is the SSH-friendly companion report. It shows the batch
verdict, device counters, and one compact section per slot with model, profile,
device id or MAC, USB identity details, port, verdict, short findings, failed
checks, and the path to the per-device `report.txt`. Missing identity and
conflicting identity sources are shown as warnings in the report, but they do
not fail the batch by themselves. Explicit `expected_mac` mismatches are
infrastructure failures as described above.

## Firmware Notes

- The default baud rate is `115200`.
- Configure Wi-Fi before using a run as a burn-in signal.
- If a device stays in the Wi-Fi config portal/AP flow, the tester may report
  missing debug UART HEALTH/measurement signals. Missing signals fail acceptance;
  they do not establish AP mode or identify a sensor fault.
- Connectivity or datalog HTTP failures can appear in `serial.log`. Stable
  `[CONNECTIVITY]` and `[DATALOG]` lines are parsed as upload observations and
  checked according to the `[uploads]` config, but they are not treated as
  keyword-alert runtime failures.

## Exit Codes

- `0`: run completed without `FAIL` findings;
- `1`: run completed and health checks produced `FAIL`;
- `2`: CLI usage, missing port, config error, or serial-open error.

## Development

```bash
uv sync
uv run altruist-tester --help
uv run altruist-tester run --help
uv run pytest
```

## Malformed PAYLOAD diagnostics

Missing, unknown or truncated PAYLOAD channels are counted separately from valid
observations and produce no sensor readings. The report shows the malformed
count; summary and events retain up to five bounded, sanitized examples with
UART line numbers. Raw serial bytes and existing verdict/exit-code policies are
unchanged. See [the parser contract](docs/sensor-log-patterns.md#malformed-payload-diagnostics)
for fields and limits.

## Measurement freshness and deduplication

Debug firmware supplies versioned UART sensor snapshots with successful
measurement sequence/time and boot identity. Repeated cached values do not
count as new measurements; new measurements with equal values still count.
The capture uses this source from the start; malformed or absent observations
cannot fall back to PAYLOAD or ordinary sensor JSON. Missing telemetry produces
FAIL/exit 1. Full JSON extraction remains available through diagnostic commands.

For slow sensors, cadence uses the explicit profile's measurement interval T:
WARN at gap/age >=T+60 seconds, FAIL at >=2T+300 seconds. The first successful
measurement has a separate wait window: WARN at >=T+60, FAIL at >=T+300.
With T=300 seconds these are 360/900 seconds and 360/600 seconds respectively.
Device measurement times measure gaps; host time since receipt extends the
last successful age even while independent HEALTH lines continue. A new equal
value refreshes freshness; cached identities do not. A recovered excessive gap
still affects the final verdict. Global `[cadence]` multipliers are rejected;
set effective firmware intervals in the per-sensor profile before capture.

Cadence needs at least three distinct successful capture measurements per
mandatory slow metric, covering two intervals. One or two give coverage WARN.
Historical cached readings do not count. Missing metrics/telemetry and explicit
failures retain their severity. Missing intermediate measurement identities
give coverage WARN; their time span is not proof that the sensor stopped.

Microphone frequency uses complete non-overlapping windows of 300 seconds of
active time, wholly after the first accepted microphone snapshot. WARN is <2 Hz;
FAIL is <1 Hz. Partial or historical windows cannot establish a frequency PASS.
A successful full audio block counts once for noiseAvg/noiseMax together.
Independent active gaps warn at >=60 seconds and fail at >=300 seconds,
including an unfinished gap during UART silence. Only a confirmed SDS pause
can exclude time, capped at the profile warmup+collection budget (20 seconds)
per cycle. Repeated flags or the same cycle cannot renew that allowance;
overruns, network work and other worker delays count toward audio gaps.

The error budget counts failed external cycles separately by sensor/channel,
including separate BME680 environment and gas channels. The first recovered
failure gives WARN; the second within any rolling 24-hour window gives FAIL
for the rest of capture. Midnight and later recovery do not reset it. Internal
retries succeeding in the same cycle do not spend the budget. An unrecovered
error at capture end fails even before a hard-gap deadline. Confirmed
pre-capture errors are historical WARN outside the current budget; a continuing
old error still fails. Uncertain start attribution or evicted failure times
produce coverage WARN unless retained evidence/counter deltas already prove a
budget breach. No error rate is inferred from UART line counts.

Known sensor read/init SUBSYSTEM reasons corroborated by the v2 ledger are
reported as warnings, with failure/recovery decided by that ledger. Unmatched
subsystem errors, overflow/contract errors, crashes and runtime/identity failures
keep their failure behavior. The sensor first-wait windows replace the common
startup deadline for sensor data; HEALTH/BUILD/BOOT startup checks remain.

Device and batch reports show [SD UART diagnostics](docs/sensor-log-patterns.md#sd-uart-diagnostics)
when present. They distinguish mount attempts, reported CSV writes, immediate
readback by sensor and low-level command warnings. A later successful readback
cannot clear an SD failure. A positive firmware write-failure delta can put
the unit on HOLD even when the individual error line was missed. On Insight,
check local BME680 and SCD4x readback separately from imported Urban rows.
Check persistence after a power cycle separately.

Cadence and flatline retain measurement time and provenance.
`summary.sensor_observations.acceptance` and the UART report section retain
capture baselines, distinct measurement counts, maximum gaps, failure counters,
rolling-budget evidence and complete noise-window counts. The observation summary
also retains repeat/loss counters, bounded firmware failure history, noise
statistics, sensor states and last successful ages. Device and batch reports
show the first UART snapshot sequence, received count and internal gaps per
selected sensor. The same counts appear in `summary.json` under
`sensor_observations.snapshot_counts` and in `batch_summary.json` under
`devices[].snapshot_counts`. See the
[versioned UART schema and limits](docs/sensor-log-patterns.md#versioned-debug-uart-observations).

Choose a capture window that covers the configured sensor intervals with a
margin. Short checks do not establish long-term flatline behavior or VOC stability.


UART v2 requires explicit expected settings for each selected physical sensor in
`[observations.settings.SENSOR]`, using the canonical names in the example
Urban/Insight profiles. `[observations]` also records `firmware_source` and
`settings_rule`; these describe the operator-selected firmware/config contract.
Review effective send/SDS intervals, gas enablement and noise pause settings
before capture. The settings tables select the sensors included in acceptance.
Standard Urban selects BME280, SDS and ICS43434. Diagnostics and readings from
additional sensors remain in raw UART/events but do not contribute samples or
sensor acceptance unless their expected settings are added to the profile.
The summary counts these snapshots by sensor in `outside_profile`.
TOML omits inapplicable null fields. An empty settings profile,
settings mismatch or settings change stops capture with exit 2, preserving raw
UART, the expected/declared values, rule provenance and observed BUILD in the
summary/report. This does not declare a sensor defect. The device declaration
never changes the expectation automatically. Unknown BUILD remains unknown.
Malformed required fields or contradictory counters/history are contract
FAIL/exit 1; v1 has no acceptance fallback.


### Limited sensor activity acceptance

Use `configs/urban-activity.example.toml` or
`configs/insight-activity.example.toml` to explicitly request acquisition activity
checks for `ICS43434.main` or `BME680.gas`. The ordinary profiles require full
measurement acceptance. Select the profile before capture; the device cannot
opt itself into reduced requirements.

The activity profiles require new evidence after the first received baseline.
A gas probe must report new transferred data with nonzero raw resistance. A
microphone probe must report an error-free complete 8192-byte I²S block with a
varying, nonconstant signal and some samples away from the digital rails.
Controller initialization alone does not confirm a connected microphone.
These checks demonstrate exchange and signal activity, not calibrated noise,
valid gas/VOC, measurement frequency or failure-budget compliance.

A successful limited check produces **WARN**, never `PASS_CANDIDATE`; CLI exit
remains 0 when no other rule fails. Missing evidence, an unsuccessful latest
acquisition, no activity after baseline, or stale evidence produces FAIL/exit 1.
Noise activity becomes stale at 300 seconds, gas at `2*T+300` seconds; host time
continues age after the last UART receipt. Identity, contract, environment,
other sensors, HEALTH, runtime and upload checks retain their requirements.
Probes do not create `samples.jsonl` measurements. Selected channels, baselines,
latest acquisition details and limitations are saved in summary/report; raw UART
remains the source of truth.

For Insight, inspect `sensor_observations.gas_probe` in the summary and the
BME680 gas line in the report. The physical check counts fresh attempts with
positive resistance, a stable heater and a valid gas conversion after the
baseline. A count of valid probes does not establish a VOC baseline. Check
invalid reasons, unseen attempts and the consecutive valid count separately.
An activity-only profile still holds the device for review.
