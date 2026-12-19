# Raspberry Pi 24-hour Runbook

This runbook describes a 24-hour Altruist burn-in test on a
Raspberry Pi or another Linux host.

Use `_debug` firmware for USB sensor acceptance and diagnostic burn-in.
Detailed sensor/protocol diagnostics and diagnostic SD files are debug-only.
Release, including Testing/release, retains a bounded operational USB/web log
with named Off / Errors only / Events modes, BUILD identity and an explicit
status snapshot that preserves the mode. Release has no acceptance sensor JSON
or periodic HEALTH. Mode changes are live; Save and restart persists the current
mode and reboots. There is no separate numeric input. Debug exposes only modes
allowed by its forced minimum (normally Detailed and Most detailed).

USB acceptance checks the firmware contract after the complete capture, before
sensor rules. A BUILD `profile=release` exits **2** (unsuitable configuration), with no sensor verdict.
Debug with missing signals remains **FAIL / exit 1**. Missing
BUILD does not imply release: normal strict rules and the existing missing-BUILD
warning apply. Missing profile metadata also warns; unknown explicit profiles
or conflicting BUILD identity fields exit 2. Stable/Testing never selects a
profile. Late BUILD is used for this decision and retains the startup warning
when normal rules run. Prepare debug firmware before a new acceptance capture;
use the diagnostic procedures for release logging checks. Batch isolates workers,
continues other slots, and exits 2 if any worker has a configuration/serial error
(otherwise 1 for health FAIL, 0 without FAIL). A failed batch aggregate is an
execution result; consult each slot's worker error before diagnosing hardware.

Keep the exact commit, target, language, channel and profile with each capture.
A successful debug run does not validate release firmware.

The [maintained diagnostic procedures](diagnostic-procedures.md) provide safe
summaries, explicit startup/cadence windows, bounded HTTP checks and durable
per-attempt checkpoints. Raw startup logs may contain credentials; use safe
extraction instead of printing matching configuration lines.
If you attach to a running device, compare boot counters and uptime across
the USB open. Record a USB reset separately from a power cycle.

## Goals

- Keep one assembled device powered over USB-C for 24 hours.
- Capture raw UART logs for the whole run.
- Verify expected sensor data, value ranges, flatlines, update cadence, runtime
  counters, serial silence, and crash/error keywords.
- Preserve artifacts that are easy to inspect over SSH after the run.

Exact EPD maintenance messages do not trigger WATCHDOG alerts. Real watchdog
and other runtime keyword failures produce FAIL/exit 1 in summary/report;
see the [keyword contract](sensor-log-patterns.md#runtime-keyword-alerts).
Keep serial.log for the original evidence.

## Hardware Setup

Use:

- Raspberry Pi 4/5 or a small Linux mini-PC with reliable power supply;
- stable network access for SSH;
- enough free disk space for run artifacts;
- Altruist device connected over a USB-C data cable;
- firmware already configured for Wi-Fi.

For a multi-device stand, also use:

- powered USB hub with enough ports for the batch;
- one USB-C data cable per device;
- visible physical labels on hub ports, for example `slot-01`, `slot-02`;
- stable power for both Raspberry Pi and hub.

Avoid unpowered hubs for overnight runs. Several ESP devices can draw enough
current during boot, Wi-Fi activity, or reconnects to make an unpowered hub look
like a flaky serial problem.

Before starting a burn-in run, make sure the device is not in Wi-Fi AP/config
portal mode. Current firmware may produce no useful serial logs while waiting
for Wi-Fi provisioning, and the tester will correctly report serial silence.

## Pi Setup

Install project dependencies:

```bash
cd ~/altruist-tester
uv sync --locked --dev
```

Make sure the current user can access serial devices. On Raspberry Pi OS this
usually means being in the `dialout` group:

```bash
groups
sudo usermod -aG dialout "$USER"
```

Log out and back in if the group was just added.

## Find the Device Port

List detected ports:

```bash
uv run altruist-tester ports
```

For a one-device setup, `--auto` is acceptable. For a real 24-hour run, prefer a
stable path from `/dev/serial/by-id` when available:

```bash
ls -l /dev/serial/by-id/
```

Example:

```bash
/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_123456-if00
```

For a multi-device hub, inspect both stable serial namespaces:

```bash
ls -l /dev/serial/by-id/
ls -l /dev/serial/by-path/
```

Use them differently:

- `/dev/serial/by-id/...` follows the concrete USB serial identity of the
  device. It is useful for confirming which physical Altruist board is present.
- `/dev/serial/by-path/...` follows the physical USB topology. It is better for
  batch configs because it maps naturally to a labeled hub slot.

To prepare a stand, plug one device into one labeled hub port at a time, run
`uv run altruist-tester ports`, and write down which `by-path` entry belongs to
that label. Then repeat for the next slot. When all devices are connected, run
`uv run altruist-tester ports` again and check that every expected port is
listed.

## Acceptance on the stand

Prepare a [unit acceptance record](unit-acceptance.md) for each device.
Record the physical revision, enclosure and fitted features before capture.

1. Close serial consoles, including Web Serial tabs. Confirm each MAC with
   `altruist-tester ports`. Assign the model from the label and select the
   matching debug UART v2 profile. Check expected settings and prepare Wi-Fi.
   For paired Urban dBA measurements select `urban.example.toml`.
   For firmware exposing only microphone or gas activity probes, substitute
   `urban-activity.example.toml` or `insight-activity.example.toml` as applicable.
   Keep the measurement limitation open for final review.
2. Select a [capture mode](../README.md#acceptance-modes). For `quick`, use
   the 16-minute default to allow for three slow readings after attachment.
   An explicit `batch.duration` overrides the default. Replace the example
   MACs. Use a new filename and inspect both mappings before starting.

```bash
uv run altruist-tester batch-generate --mode production --output pair.toml \
  --urban-mac 01:02:03:04:05:06 --urban-profile configs/urban.example.toml \
  --insight-mac 01:02:03:04:05:07 --insight-profile configs/insight.example.toml
uv run altruist-tester batch --config pair.toml --dry-run
uv run altruist-tester batch --config pair.toml --wait-port
```

3. For production, disconnect power after the dry run and before the last
   command. Wait for the workers to wait for ports, then power up each unit.
   Check for one BOOT with `power_on_reset` (code 1), matching HEALTH and a
   stable or testing debug BUILD. The startup window also bounds the BOOT
   delay and the apparent prior uptime at capture start. Inspect `startup`
   for reset cause, first uptime and host receipt times. With a late USB
   connection, look for BUILD after the next periodic HEALTH (normally
   within a minute). If still missing, request a status snapshot from that
   device's web UI during capture.
   For `BUILD_OR_ID_MISSING`, confirm the MAC and check the reported commit
   (7–40 hexadecimal digits) against the intended firmware. A repeated
   identical BUILD is fine. If BOOT was missed or the unit was
   reset via USB, repeat production from power-on. Preserve other failures.
   A release build cannot supply the required measurements.
4. Read DECISION in the final table and the action below each slot. The
   technical counts include failed runs due to setup or USB errors. Check
   `batch_report.txt` for all findings. For RETEST check
   the cable, power and port, then run that slot alone with the same mode,
   MAC, model and profile. A `missing_serial_port` result includes a timed-out
   wait for a named port. Check enumeration and the configured path before
   repeating. No sensor verdict is available. Preserve both directories.
   Escalate recurring gaps across units before blaming a sensor. Keep HOLD and FAIL units
   separate until reviewed. If a slot shows ERROR despite a worker exit of
   0, inspect `summary_error`, free disk space and the worker logs. Preserve
   the incomplete run, resolve any conflicting ID and repeat the slot.
   After an EPD BUSY timeout, visually confirm several screen changes
   against current readings. If the full refresh retry also timed out,
   inspect the display and repeat the check. BUSY release cannot confirm
   the image. Several messages can describe the same incident. A quick
   check cannot clear a unit for shipment.
5. For a single-slot repeat, substitute the previous batch directory and the
   exact slot name from its report. Keep the model, MAC and mode unchanged.
   Match the duration except for a [sensor recovery repeat](#repeating-a-recovered-sensor-cycle).
   Confirm the current port and profile, then remove `--dry-run`.
   Review the linked reports together. Never combine partial windows.

```bash
uv run altruist-tester batch --config pair.toml --previous-batch runs/batch_ID \
  --retry-slot urban-010203040506 --dry-run
```

6. Look up the full MAC from the label with
   `uv run altruist-tester history --mac 01:02:03:04:05:06 --runs-dir runs`.
   Repeat for each output directory used. Check the original reports for
   each slot, including failed attempts. Keep complete run and batch folders.
   For an incomplete history inspect the listed directories before drawing
   conclusions. A label, slot name or path alone cannot confirm the MAC.
   When the USB and UART IDs conflict, look up each MAC and verify the
   physical labels and port assignments. A conflicting slot cannot be
   linked as a retry. Resolve the mismatch before starting a new batch.
   Record the links to all attempts in the unit's final checklist.
7. Finish the manual checks and verify the actual release build and first
   start against the approved configuration. Keep incomplete units aside.
   Store the completed record separately from the generated reports.

For a shift review, run `uv run altruist-tester history --runs-dir runs`.
Keep each batch or standalone capture only once in the chosen directory.
Check incomplete records before comparing first PASS by model and mode.
Compare linked repeats with their original results. Only explicit links to
an earlier matching batch ID, slot, MAC, mode, model and required repeat
duration establish the previous outcome. A repeat outside this archive starts from UNKNOWN.
An independent later run does not establish a retry link. Check per-unit
reports for firmware and profile changes. Match the `USB=` path in a unit's
history to the group totals for that stand. Keep the computer, hub location
and wiring fixed during this comparison. If several MACs show RETEST on one
path, check a known good device and cable there, then change one factor at
a time. Compare the reasons before attributing a fault to a port. A missing
path gives no evidence about the socket.

## Checking network results

Run `uv run altruist-tester batch-review runs/batch_ID` on a finished
batch with one worker folder per slot. The command compares serial open
and capture errors, missing ports, oversized lines, invalid UART snapshots
and jumps in snapshot sequence within one sensor and boot. It also compares
failed sends by channel and numeric code. Map attempts are grouped by route
(including unclassified) and show whether the two reported hosts match.
Health probes are excluded. Fallback can still succeed after a failed attempt.

Check the nearest pair in different slots for each signal. Clock times are
from the host. A gap is noticed at the next snapshot. A large delta is
possible even for the nearest pair. Compare the times with USB events on
the stand, device uptime, access point availability, DNS and service logs.
Proximity alone cannot identify the cause. Check each report separately
even when no pair was found. Missing worker folders or unreadable event
files interrupt comparison with exit 2.

Compare `map_sends` across slots. Check CPS and legacy attempts, HTTP
codes, interrupted sequences and fallback successes. Keep datalog separate.
Datalog RPC codes, including 1010, are diagnostic. Do not hold a unit
for an absent datalog record or a rejected blockchain write.
For unclassified events verify the debug build and UART continuity. For
401/403 check time, endpoint and authorization. For repeated 5xx responses
across devices compare UTC timestamps in `events.jsonl` and check the service
before isolating a unit. A successful fallback leaves the failed route open
for review. To verify actual delivery, locate a new reading for this device
in the intended service during this run. Keep that evidence separate from
the transport report.

## Comparing units

Select one group of assembled units of the same model, board revision,
enclosure, profile and orientation. Place them together away from local
heat sources. Verify this manually. Choose the warmup time for the test
conditions. The following slot names and 30 minutes are examples.

```bash
uv run altruist-tester batch-review runs/batch_ID \
  --peer slot-01 --peer slot-02 --peer slot-03 --warmup 30m
```

The comparison requires distinct USB identities, consistent debug BUILD
commits and a common capture interval after warmup. It uses successful
UART v2 measurements by estimated measurement time. The end of the window
is the earliest capture end, capped at the requested duration per unit.
Temperature and humidity from different sensors are kept separate.
Pressure follows the same normalization to hPa as the range check.

Each device contributes one median per series. The reference is the median
of these medians. Delta is the unit median minus this reference. Check
sample counts, missing units, original verdicts and UART issues. One unit
alone cannot supply a reference. A small or incomplete group is a weak
reference.

For three or more units, also check `Matched rounds` for each metric.
The BUILD target and the sensor settings must agree. Each round uses one
fresh reading per selected unit, in time order, without reuse. Estimated
measurement times must span at most 60 seconds and strictly less than
half the configured measurement interval. A missed reading can remove
a round. The report keeps the full-window medians above it for comparison.

- `max spread` is the widest time span among matched rounds.
- `matched delta` is the median of the unit's signed differences from
  the group median **within each round**. It can differ from the
  full-window delta when some units missed readings while conditions changed.
- `above` and `below` count rounds on each side of the median. Equal
  readings count toward the total only. Humidity differences are in
  percentage points.

The report suggests swapping positions only if the same unit is uniquely
farthest from the median on the same side in every round, with at least
three rounds. Even a small difference can repeat. Consider its size and
local conditions before repeating. Keep the same warmup and peer group,
record the new positions and check whether the difference follows the
unit or stays at the position. A shared bias can affect the whole group.
This comparison sets no rejection limits and makes no enclosure corrections.

## Start a 24-hour Run

Create a dedicated artifact directory:

```bash
mkdir -p ~/altruist-runs
```

Start the run inside `tmux` so it survives SSH disconnects:

```bash
tmux new -s altruist-24h
```

Urban device:

```bash
uv run altruist-tester run \
  --port /dev/serial/by-id/<device-id> \
  --duration 24h \
  --config configs/urban.example.toml \
  --output-dir ~/altruist-runs
```

Insight device:

```bash
uv run altruist-tester run \
  --port /dev/serial/by-id/<device-id> \
  --duration 24h \
  --config configs/insight.example.toml \
  --output-dir ~/altruist-runs
```

Map health GET probes select a server and do not count as upload attempts or
failures. `health_checks` and `health_check_reasons` preserve them separately
in summaries and reports. A local error before the attempt is not a POST.
See the [health-probe and upload classification](sensor-log-patterns.md#map-server-selection-and-upload-outcomes).

In each device profile select the route enabled on the device. For example,
to require a CPS HTTP acceptance, use the following section.

```toml
[uploads]
route = "cps"
mode = "required"
```

For JSON/CSV use `route = "legacy"`. One unambiguous Legacy POST attempt
is sufficient, even if the request fails. RWS membership and subscription
are unnecessary for this check. For CPS require one matching attempt and
success with HTTP 200–208. Verify endpoint availability and authorization.
If the service is offline and the check is optional, set `mode = "optional"`
before the run. Missing evidence remains visible without blocking acceptance.
With `required`, inspect the HOLD reason and retry after correcting the setup.
With `disabled` only diagnostics remain.

Replace any aggregate uploads settings and threshold tables in acceptance
profiles. Check the route and mode per slot in `batch --dry-run` with an
acceptance mode. Read the Map check line in each report, including slots
with no observed uploads. Review `devices[].map_check` in the batch summary.

C6 Map sending prefers protobuf; an empty custom protobuf URL uses a
built-in endpoint. Success skips legacy JSON and its `[PAYLOAD]` metadata;
both Map toggles mean JSON fallback, not unconditional dual-send. Confirm
debug sensor snapshots with `_observations` v2 and `[HEALTH]` during a preflight
run before starting 24 hours, including Insight VOC/gas when applicable. BME680 and
SCD4x have a minimum 300-second fetch interval; cover the configured interval
with a margin; for example, allow at least 330 seconds for a 300-second interval.
Datalog upload observations depend on configuration/encryption. Release
intentionally lacks this debug UART contract and exits 2 when identified by
BUILD. Debug with missing measurements fails acceptance (exit 1), regardless
of upload success.

Legacy fallback cannot confirm CPS. A cloud `202` confirms HTTP acceptance.
Map visibility and chain finalization require separate end-to-end checks.
C3 uses legacy uplink only.

For observed Insight BME680 JSON, constant `voc_ppb`, `voc_index`, `voc_level`,
and `voc_spikes_today` are allowed; do not provoke pollution to make them change.
Default ranges require integer `voc_ppb` 0–10000, index 0–100, level 0–3, and
daily count 0–65535. Bounds use the existing `sensor_ranges` configuration.
`voc_ppb` (JSON unit `ppb`) is a relative MOS/ABC scale, not laboratory TVOC.
Diagnostic procedures require all six VOC/gas fields, including `voc_ppb`.
The ordinary Insight presence preset requires temperature, humidity and pressure.
Level -1 gives WARN for unavailable VOC, including a
transient occurrence; inspect raw evidence and gas resistance/baseline.
Late UART capture cannot prove warmup completion or ABC readiness. The daily count may reset
at the device's local midnight/time synchronization or survive a reboot;
no monotonicity is required. Runtime reboot failures and gas diagnostic
flatline/cadence checks still apply. These rules do not add readable release
VOC samples; confirm the available measurement source during preflight.

## Start a Multi-device Batch

The same CLI workflow works over SSH on other supported hosts and ordinary
powered USB hubs. The host model and hub model are not configuration requirements.
Keep device profiles on the host and generate each new batch there, without
copying TOML device sections or transferring a new batch from another computer:

```bash
uv run altruist-tester batch-generate --output batch.toml \
  --output-dir /home/pi/altruist-runs --baud 115200 \
  --urban-profile configs/urban.example.toml \
  --insight-profile configs/insight.example.toml \
  --urban-mac 10:51:DB:01:0D:54 --urban-mac 10:51:DB:01:0D:55 \
  --insight-mac 10:51:DB:01:0C:70 --insight-mac 10:51:DB:01:0C:71 \
  --insight-mac 10:51:DB:01:0C:72 --insight-mac 10:51:DB:01:0C:73 \
  --insight-mac 10:51:DB:01:0C:74 --insight-mac 10:51:DB:01:0C:75
```

Replace these sample MACs with the actual devices. For six Urban or three Insight,
repeat only that model's MAC option and supply only that model's profile.
Generation matches connected USB identities and rejects missing/ambiguous matches,
duplicate MACs, and existing output files. Add `--dry-run` to review the TOML
without writing it. Neither generation nor preview opens serial ports.

`--output` names the new configuration file; `--output-dir` names the directory
for the whole batch, including reports, worker logs and device evidence. The
generator always writes `output_dir` and `baud` into `[batch]`; omitted options
use `runs` and `115200`. `--baud` accepts positive integers and applies to every
slot. A relative `output_dir` is resolved from the working directory where you
launch `batch`, whereas profile paths are relative to the TOML directory. Prefer
an absolute output directory when launching from different SSH/tmux directories.
Generation and preview do not create the artifact directory. Check the loaded
values with `batch --config batch.toml --dry-run` before starting capture.
For manual configs use distinct slot directory names. For example, `rack / 1`
and `rack-1` both produce `rack-1` and fail preflight.

To prepare before connecting devices, add an explicit `--port-template` matching
your stand, for example
`--port-template '/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_{mac}-if00'`.
This particular example applies only when actual USB/by-id metadata has that
format. Use `ports` and `/dev/serial/by-id` to verify it. `{mac_lower}`, `{id}`
and `{id_lower}` are also supported. Review `UNVERIFIED` pending paths before
saving. The generated `expected_mac` requires real matching USB serial metadata
at startup; a path string alone is insufficient. Bridges with an unrelated USB
serial need a manual configuration instead. Relative profile paths are generated
from the output TOML directory. The destination directory must already exist.

Start and observe a generated batch in the SSH `tmux` session:

```bash
uv run altruist-tester batch --config batch.toml --require-expected-mac --dry-run
uv run altruist-tester batch --config batch.toml --require-expected-mac \
  --wait-port --wait-port-timeout infinite
```

`--require-expected-mac` rejects the whole batch with code `2` if any slot lacks
`expected_mac`, listing every missing slot before any worker or run artifact is
created. Preview works while devices are absent; a declared MAC is not a physical
USB verification. Real workers still check USB/UART identity at capture time.
Use TOML for this mode; explicit `--port` slots have no expected MACs. Omit the
flag for the existing manual workflow with bridges that cannot expose a MAC.

Plug expected devices in at any pace. Each slot waits independently and receives
the full configured capture duration after its port opens. Other USB devices are
not added. An absent expected device keeps the batch unfinished; Ctrl+C/SIGTERM
stops waiting and capturing workers and retains completed workers' results.
Interrupted raw captures remain on disk but have not completed acceptance.
No automatic reset or Wi-Fi preparation/retry is enabled. Existing finite wait
timeouts remain available, with two minutes as the default.

Create a batch config that maps each physical hub slot to a `by-path` port and
to the correct tester profile:

```toml
[batch]
duration = "24h"
baud = 115200
output_dir = "/home/pi/altruist-runs"

[[devices]]
slot = "slot-01"
model = "urban"
port = "/dev/serial/by-path/<hub-port-for-slot-01>"
config = "/home/pi/altruist-tester/configs/urban.example.toml"

[[devices]]
slot = "slot-02"
model = "insight"
port = "/dev/serial/by-path/<hub-port-for-slot-02>"
config = "/home/pi/altruist-tester/configs/insight.example.toml"
```

Do not rely on USB metadata to select Urban or Insight rules. The USB identity
answers which concrete board is connected; `model` and `config` answer how that
slot should be tested.

Preview the setup before opening serial ports:

```bash
uv run altruist-tester batch --config /home/pi/batch.toml --dry-run
```

The dry-run should show:

- every slot from the config;
- every expected `by-path` port;
- the effective Urban or Insight profile for each slot;
- detected USB identity when the port is present.

Start the batch inside `tmux`:

```bash
tmux new -s altruist-batch
uv run altruist-tester batch --config /home/pi/batch.toml
```

In a TTY the command updates a screen about once a second, showing total
elapsed time, worker counts, the artifact directory and compact aligned rows
for slots. Devices appear consecutively below shared column headings; narrow
windows split metric columns into groups with repeated slot/state columns.
Color distinguishes states, errors and observations; use `NO_COLOR=1` to
disable it. Green capture/telemetry/Wi-Fi cells do not establish acceptance.
It works with the terminal provided by SSH/tmux. Enlarge the terminal if a
clipping notice appears. On completion or interruption the screen/cursor are
restored and a compact results table is printed: slot, verdict, worker exit
code and short finding codes/error reason. Final rows keep configuration order;
serial errors show the cause without the long port prefix. The full message
remains in reports. Completed live rows show `—` for STATUS AGE.
Check WARN even for worker code 0;
ERROR identifies infrastructure failures and INTERRUPTED cancelled workers.
Acceptance modes wrap the full decision reason and action. Other runs
abbreviate long reasons. Use the printed `Report:` path for full details.
The `Artifacts:` path contains worker logs; full commands are retained in
`batch_summary.json` instead of long startup lines. `TERM=dumb` uses
sequential output. With redirected output, counters are printed about every
ten seconds; state changes, first bytes and first telemetry are polled every
second and printed when observed.
`WAIT_PORT` shows elapsed waiting
and remaining time or `unlimited`; `OPENING` identifies an attempted open;
`CAPTURE open=yes` shows an open port, capture duration/percentage, received
bytes/first-byte receipt, UART silence, parsed telemetry and HEALTH/sample counts.
The single-device progress counter `health` also counts parsed `[HEALTH]` records;
these counts do not establish sensor validity.
The last Wi-Fi HEALTH state includes its age; `unknown` means no observation,
and `OK` does not prove IP readiness or sustained stability. HEALTH contains
runtime/link counters, device time and optional reset context, as described in the
[health contract](sensor-log-patterns.md#health-contract). A silent open port
does not establish AP mode or a Wi-Fi failure. Worker failures include the exit
code and diagnostics on this console. Snapshots have `status_age` so stale status
is visible. Total batch time has no percentage because capture starts differ.

For intermittent upload errors, check host time synchronization and the
reported `host receipt minus device (s)`. A positive value means the host
recorded a later second. Inspect individual `dev_metrics` timestamps in
`events.jsonl` around failed sends. Consider network time setup on the
device, whole-second rounding, USB buffering and host delays. Check the
service logs separately. The time difference cannot establish the cause
of an HTTP response or confirm delivery.

Output remains line-oriented when redirected to a file. Each slot's
`worker.progress.json` is a bounded atomic status snapshot, separate from the
run's UART/evidence artifacts; it is not a resume checkpoint. USB MAC mismatch,
unavailable required USB identity, or conflicting observed UART identity stops
that slot with infrastructure code `2`; neighboring slots continue.
`batch_report.txt` includes worker exit codes and available error reasons,
including expected/observed MAC. The reason comes from the failed run summary,
then an ERROR snapshot or a bounded stderr tail if no usable summary exists;
worker launch errors are also retained. Full worker stdout/stderr stay in the
slot directory. `batch_summary.json` exposes `worker_returncode` and
`worker_error` in `devices` and `device_results`.

Detach from `tmux` with `Ctrl-b`, then `d`.

Reattach later:

```bash
tmux attach -t altruist-24h
```

or, for the multi-device session:

```bash
tmux attach -t altruist-batch
```

## Live Checks

The CLI progress line should show increasing elapsed time, serial line and byte
counters, parsed samples, and current serial silence.

In another SSH session, inspect the latest run directory:

```bash
latest_run="$(ls -td ~/altruist-runs/* | head -n 1)"
echo "$latest_run"
tail -n 50 "$latest_run/serial.log"
tail -n 20 "$latest_run/events.jsonl"
tail -n 20 "$latest_run/samples.jsonl"
```

For a batch run, inspect the latest batch directory:

```bash
latest_batch="$(ls -td ~/altruist-runs/batch_* | head -n 1)"
echo "$latest_batch"
cat "$latest_batch/batch_report.txt"
python -m json.tool "$latest_batch/batch_summary.json" | less
```

Per-device worker logs are under:

```text
<batch-dir>/devices/<slot>/worker.stdout.log
<batch-dir>/devices/<slot>/worker.stderr.log
```

Each worker then writes the normal single-device artifacts inside its slot
directory.

If `serial.log` stays empty for several minutes, check:

- USB-C cable and power;
- selected serial port;
- device Wi-Fi provisioning state;
- whether another process has the serial port open.

Capture counts complete UART lines for parsing and keeps all received bytes in
`serial.log`. If the capture ends mid-line, the trailing bytes remain available
for diagnosis in the raw log.

## After the Run

The command exits with:

- `0` when the run completed without `FAIL` findings;
- `1` when health checks produced `FAIL`;
- `2` for CLI/config/serial-open errors.

Inspect the latest artifacts:

```bash
latest_run="$(ls -td ~/altruist-runs/* | head -n 1)"
cat "$latest_run/report.txt"
python -m json.tool "$latest_run/summary.json" | less
```

Start with `report.txt` for the human summary, then use `summary.json` for the
full verdict and per-rule payloads. Keep `serial.log` as the source of truth for
firmware/parser investigations.

For batch runs, start with `batch_report.txt`. It shows the overall verdict,
per-slot verdicts, device identity, model/profile, short findings, and links to
per-device reports. If identity is missing or conflicting, the report shows a
warning for that slot without failing the batch by identity alone.

## Expected First-run Outcomes

For a healthy configured device:

- `serial.log` grows throughout the run;
- `samples.jsonl` contains all expected sensor metrics;
- `summary.json` has `samples_seen: true`;
- `sensor_presence.status` is `ok`;
- `serial_silence.status` is `ok`;
- `runtime_counters.status` is `ok`;
- when the selected route is `required`, the Map check shows `confirmed`
  for a Legacy attempt or a matched CPS HTTP success;
- final `rules.verdict` is either `PASS_CANDIDATE` or `WARN`.

`WARN` is acceptable for the first real long run when it points to tuning needs,
for example a threshold that is too strict for the current firmware cadence.
`FAIL` should be investigated before accepting the device.

## What to Save

For a production record or bug report, keep the whole run directory:

```text
serial.log
events.jsonl
samples.jsonl
summary.json
report.txt
```

If sending a compact result to chat or an issue, start with `report.txt` and add
the relevant `summary.json` section.

## Inspect malformed PAYLOAD diagnostics

Check the report's malformed observation count, then
`summary.json` → `payload_observations` for counts/reasons and the first five
bounded examples. Use each example's one-based `line_number` to locate the
original bytes in `serial.log`; do not edit run artifacts. Further malformed
records still increment counters. Missing/unknown channels are excluded from
normal payload statistics and readings; this diagnostic alone adds no severity.
See
[the parser contract](sensor-log-patterns.md#malformed-payload-diagnostics)
for the exact fields and bounds.

Physical presence requires each preset's metrics from its named JSON sensor,
with aliases normalized. PAYLOAD samples are excluded from measurements. Imported Urban readings cannot
confirm a physical module; missing pairs fail and are listed in summary/report.
Use `expect.metrics` alone for checks that intentionally accept any source.
See [presence semantics](sensor-log-patterns.md#physical-sensor-presence).

## Investigate an SD failure on Insight

Check the SD UART section in `batch_report.txt` or the device's `report.txt`.
Start at the first CRC/token warning or last SD subsystem error in `serial.log`.
Use `sd_diagnostic` and `subsystem_event` in `events.jsonl` to trace subsequent
mount attempts and CSV writes by line number. A later CSV message leaves the
original failure in place. If no write appears, check the capture duration
and UART gaps before concluding that logging stopped. Late attachment can
miss a successful mount. Keep the entire run for investigation.

For a supplied card, check `SD CSV readback verified` by sensor, especially
SCD4x and BME680. A system or imported Urban row alone does not confirm
their files. If `SD_WRITE_FAILURE_REPORTED` appears, check the write-failure
deltas against individual errors and the previous logging interval. They
may describe the same failures. Keep the unit on hold until checked. The check
reopens the file on the device and compares the new bytes with the intended
row. An unconfirmed write requires a separate file check. After a safe
shutdown, inspect a new timestamp and values from this run on the supplied
card. If the check fails, keep the files intact and repeat with a known-good
card to distinguish the card from the slot. Keep both results.

## Check measurement freshness and deduplication

Compare the per-sensor UART snapshot counts in `batch_report.txt` with the
contract issues in each device report. A gap can include a rejected line, so
counting both can overstate loss. A high first sequence can reflect late
attachment. Use the measurement and failed-cycle counters to assess the sensor
itself. A single snapshot can carry several metrics or just a state change.

Use the existing Urban/Insight profiles and expected-MAC guard. The first
versioned UART stream is required throughout capture; inspect
`summary.sensor_observations.source` for `serial_observation_v2` and require no
contract issues. Presence must come from each expected physical sensor. Compare
duplicate counts with accepted samples: cached observations must not
increase measurement counts. For each slow sensor, use its explicit profile
interval T: gap/freshness WARN >=T+60 seconds, FAIL >=2T+300; first wait WARN
>=T+60, FAIL >=T+300. Global `[cadence]` settings are rejected. Require three
distinct successful capture measurements per mandatory slow metric; one or two
are coverage WARN, and missing/failed measurements retain their severity.
See the [schema and artifact semantics](sensor-log-patterns.md#versioned-debug-uart-observations).

Choose a capture window that covers the configured sensor intervals with a
margin. Keep measurement intervals and network/encryption settings consistent
with the intended operating conditions. Short checks do not replace full burn-in
or long-duration VOC observation.


Before opening serial, select an explicit UART v2 profile and review
`observations.firmware_source`, `observations.settings_rule` and each canonical
sensor table in `observations.settings`. Adjust expected effective values before
capture; do not copy observed settings into the profile during acceptance.
The example profiles assume 30 s send and 300 s SDS settings. For noise without
active SDS set both SDS timing expectations to zero. Inapplicable null fields
are omitted from TOML. Standard Urban selects BME280, SDS and ICS43434.
Other sensors remain diagnostic-only unless their expected settings are explicitly
added to the profile; inspect `sensor_observations.outside_profile` and raw
UART/events for those records. Settings mismatch/change for a selected sensor
stops capture immediately with
exit 2. Inspect `sensor_observations.profile_error`, expected settings, declared
settings and BUILD in summary/report, correct the environment/profile, and start
a new capture. This outcome is a setup problem, not a sensor defect. Missing
required fields and contradictory counters/history remain FAIL/exit 1.


### Interpret UART v2 acceptance evidence

Inspect `sensor_observations.acceptance` in the summary/report for capture
baselines, measurement counts, retained gaps and per-channel failed cycles.
A recovered first failed external cycle gives WARN; a second in a rolling
24-hour device-time window fails for the rest of capture. Unrecovered errors
fail at capture end. Confirmed historical failures warn without spending the
capture budget; active old failures still fail. Uncertain attribution and
missing bounded-history timestamps require coverage WARN unless a budget
breach is already proven. BME680 gas and environmental budgets are separate.

Use `measurement_coverage.recovery` to match each affected channel to its
failure journal in the same boot. Times are milliseconds since device start.
Check the reason, missing records and the recovery time after the last failure.
For slow sensors, `timely_streak` counts consecutive observed successes.
All physical channel metrics must advance together. A gas recovery does
not require a VOC calculation. Repeated values with unchanged
identities add nothing. A jump over unseen successes, an error, a delay or
snapshot age of at least T + 60 seconds breaks the streak. Check the final
age separately in the cadence report. Even three timely readings cannot
clear a finding. For audio use the complete active windows below.

For full Insight production, check `measurement_coverage.gas_readings.valid`
for at least three fresh physical readings and `updated` for the separate
VOC calculation count. Check the driver, positive resistance, GAS_VALID
and HEAT_STAB. For `GAS_EVIDENCE_INCOMPLETE`, verify the debug build and
profile before repeating. With valid physical readings, `initial_wait`
alone requires no repeat in production. Investigate later gaps independently.

For the separate VOC sample, run one Insight using the full profile and
`--mode soak --duration 48h`. Review initial waiting, fresh estimates and
later gaps. Quick and soak still require three fresh calculations and can
report `VOC_INITIAL_WAIT` for a late first calculation. The separate sample
can run in parallel with production.

For an Insight activity profile, inspect the BME680 gas line and
`sensor_observations.gas_probe`. Check the heater and gas validity flags
after a failed conversion. If attempts are unseen or stale, check USB and
capture another full window. Compare the invalid reasons with the sequence
of fresh valid readings after the failure. Keep the device on hold even
when this physical evidence is good. The probe does not test VOC readiness.

For microphone frequency, require complete 300-second active-time windows
starting after its accepted baseline. <2 Hz warns; <1 Hz fails. Partial,
historical or missing windows cannot establish a frequency PASS. Audio gaps
warn at 60 seconds and fail at 300 seconds even if average frequency is good
or HEALTH is still arriving. Only confirmed SDS time up to the profile's
warmup+collection budget (20 seconds per cycle) is excluded. Overruns and
network/worker work remain active delays. A still-active SDS flag cannot
extend the allowance indefinitely.

Compare `measurement_coverage` in the run and batch reports. A single
ICS43434 snapshot represents many blocks, including the latest running
average and maximum. Look for missed UART snapshots separately. Check
the minimum full-window rate, block failures and gaps together. The slow
metric percentage is informational. A missing required sensor can have
zero readings even when its peers have full coverage. If a device rebooted,
review its boot history instead of combining the two periods.

Choose a capture duration sufficient for the required evidence rather than
extending it automatically. At T=300 seconds, roughly 20 minutes is a useful
short-check allowance, but it cannot guarantee three successful measurements
or replace a separately scheduled burn-in. Short programming checks may
legitimately retain coverage WARN. Review the selected debug firmware's v2
and driver-success telemetry before using hardware results for acceptance.


## Repeating a recovered sensor cycle

1. Look for `SENSOR_RECOVERY_RETEST` on a production slot. Match
   `acceptance.sensor_incident` to the device journal and
   `measurement_coverage.recovery`. One physical acquisition can affect
   multiple metrics or both BME680 channels. All affected channels need a
   recovery timestamp and three consecutive fresh readings within their
   timing limits. Only warnings explained by this cycle may remain.
2. Set `[batch]` to `mode = "production"` and `duration = "90m"`. Keep
   the required Map route and any selected sound check with the same
   threshold and a fresh cue. Use the single-slot command above with
   `--previous-batch` pointing to the original batch. Check the dry run,
   then repeat from power off with `--wait-port`.
3. Use the slot decision in the new batch report. The nested run describes
   the latest capture alone. A clean PASS with verified identity, power-on
   and at least 5400 seconds of actual capture closes the incident
   (`SENSOR_RECOVERY_CLEARED`). Check `capture_elapsed_seconds` in the
   summary. Time waiting for the USB port does not count.
4. A repeated failure of the same channel gives FAIL. Another affected
   channel requires HOLD unless an independent failure already gives FAIL.
   An earlier FAIL or HOLD still requires review, even if an intervening
   capture was interrupted. When the sensor repeat is incomplete, inspect
   the interruption and link the next full repeat to the original
   `SENSOR_RECOVERY_RETEST` batch. A clean capture linked only to the
   interrupted attempt cannot close the incident. Technical verdicts and
   exit codes describe the current capture. A technical WARN can therefore
   accompany a linked FAIL. Preserve both reports and check history.

An unconfirmed startup error, incomplete evidence, missed UART data or
an unrelated warning cannot qualify for this exception. A failure at the
end of a capture retains its original decision even if a later capture
shows recovery. Keep quick checks separate. For a display or SD incident,
document the visual or readback checks in the unit record for manual review.

## Urban sound check

Use the full `urban.example.toml` profile in both cases. Production checks
fresh microphone readings, blocks, gaps and 300 s active windows by default.
For a controlled signal, verify that the debug firmware reports
[`noise.interval` block counts and levels](sensor-log-patterns.md#noise-evidence).
Place the assembled units at repeatable distances and orientations. First
compare a known good unit with its microphone opening clear and covered.
Record speaker level and placement. Choose a minimum rise that separates
the cases across all positions. There is no default acoustic threshold.

Add `--sound-rise-db "$RISE_DB"` to the production `run` or `batch` command,
with `RISE_DB` set to the chosen positive value. Check the batch with
`--dry-run` first. The live command schedules a new start six minutes ahead
unless you supply `--sound-start` with a date, time and time zone. Leave
at least four minutes before the start and eight minutes from the start
to the end of capture. Allow extra time for USB discovery and startup.

1. Keep the environment quiet for four minutes before the printed UTC start.
2. Play one steady external sound for the whole group from the printed
   start through the stop time (four minutes). The tester does not control
   the speaker. Record actual playback and repeat if timing was missed.
3. Keep the next four minutes quiet. Inspect `measurement_coverage.sound`
   for every Urban. Repeat a slot with a fresh cue and the same threshold.

The tester aligns device intervals to the first UART observation of the boot.
It drops intervals crossing phase edges, including a three-second margin,
UART timing discrepancies over three seconds, gaps in snapshot sequence,
SDS exclusions and intervals shorter than 30 s or below one block per second.
Each phase needs at least three eligible interval means. Missing evidence
gives `SOUND_INCOMPLETE` (RETEST) on an otherwise clean capture.

The median during playback must exceed both background medians by at least
the chosen rise. The backgrounds must differ by less than that rise.
A weak response or changed background gives `SOUND_RESPONSE_UNCONFIRMED`
(HOLD). Check the source, background and opening before repeating. The test
cannot identify the source of a coincident sound or certify absolute accuracy.
Other production checks still apply.

## Limited activity checks

For an explicitly reduced sensor check select `configs/urban-activity.example.toml`
or `configs/insight-activity.example.toml` before starting capture. Set their
expected effective settings to the actual device configuration. These profiles
check microphone or gas acquisition activity while preserving the other sensor
and infrastructure checks. A fresh post-baseline transfer is required; allow at
least the next scheduled acquisition and publication. A successful limited
check returns WARN and does not establish measurement validity or full sensor
acceptance. Use the ordinary profiles for full acceptance. Do not interpret
exit 0 from an activity profile as a passed burn-in. Review the selected
activity channels and probe evidence in summary/report.

For `SENSOR_ACTIVITY_UNCONFIRMED`, check the reported reasons. An unchanged
counter after a single snapshot means the capture only established a baseline.
Allow time for a second acquisition. If the latest probe reports an error,
inspect its result and error code. For stale activity, compare the reported
age with the channel limit.
