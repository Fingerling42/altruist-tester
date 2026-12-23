# Altruist test stand runbook

Use this procedure on a Raspberry Pi, LattePanda or another Linux host.
Start in the tester checkout. The commands below assume Python 3.12 or
newer and `uv`. Replace all example ports, MACs, paths and slot names.

| Task | Start here |
| --- | --- |
| Prepare a stand | [Hardware](#hardware-setup) · [Host](#pi-setup) · [USB mapping](#find-the-device-port) |
| Check a unit before sale | [Acceptance](#acceptance-on-the-stand) · [Unit record](unit-acceptance.md) |
| Set up a longer test | [24-hour soak](#start-a-24-hour-run) · [Mixed batch](#start-a-multi-device-batch) |
| Investigate a result | [Network](#checking-network-results) · [Peers](#comparing-units) · [SD](#investigate-an-sd-failure-on-insight) · [Measurements](#check-measurement-freshness-and-deduplication) |
| Repeat an incident | [Sensor recovery](#repeating-a-recovered-sensor-cycle) · [Urban sound](#urban-sound-check) |

## Goals

Use a [named mode](../README.md#acceptance-modes) for a decision on each unit.
Use duration alone for a technical capture. Both need a matching debug UART v2
profile for sensor checks. Record the firmware commit, target, language,
channel and profile. A debug PASS covers the capture only.

An explicit release or unknown BUILD profile stops a mode capture early
with exit 2. A duration-only capture checks BUILD after recording. Missing
BUILD or profile metadata leaves the strict sensor checks in effect. Missing
HEALTH or measurements on debug can still cause technical FAIL. Use the
[diagnostic procedures](diagnostic-procedures.md) for release logging.
Keep raw logs private. They can contain credentials.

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

Before testing, verify Wi-Fi provisioning. An open port with no HEALTH or
measurements is insufficient to identify AP mode or a hardware fault.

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

For a single detected serial port, `--auto` can replace `--port PATH`.
For a long run, prefer a stable path from `/dev/serial/by-id` when available:

```bash
ls -l /dev/serial/by-id/
```

Example:

```text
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
   `uv run altruist-tester ports`. Assign the model from the label and select the
   matching debug UART v2 profile. Verify the effective sensor settings,
   Wi-Fi and the [Map route and check mode](#configure-map-checks).
   For paired Urban dBA measurements select `urban.example.toml`.
   For firmware exposing only microphone or gas activity probes, substitute
   `urban-activity.example.toml` or `insight-activity.example.toml` as applicable.
   A successful limited probe still leaves the unit on HOLD.
   Use the full profile for a stage PASS.
2. Select a [capture mode](../README.md#acceptance-modes). For `quick`, use
   the 16-minute default to allow for three slow readings after attachment.
   An explicit `batch.duration` overrides the default. Replace the example
   MACs. Use a new filename and inspect both mappings before starting.
   Use one slot if you need a linked repeat for a single unit. For more
   devices repeat the MAC options. If you move the generated file, check
   its relative profile paths.

```bash
mkdir -p runs/configs
uv run altruist-tester batch-generate --mode production --output runs/configs/pair.toml \
  --urban-mac 01:02:03:04:05:06 --urban-profile configs/urban.example.toml \
  --insight-mac 01:02:03:04:05:07 --insight-profile configs/insight.example.toml
uv run altruist-tester batch --config runs/configs/pair.toml --dry-run
```

3. Check the preview and resolve any MAC mismatch. **Disconnect power**
   from the units before starting production. Run the command below and
   wait for `WAIT_PORT` on each slot before powering up the corresponding unit.

   ```bash
   uv run altruist-tester batch --config runs/configs/pair.toml --wait-port
   ```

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
   `batch_report.txt` for all findings. A shared UART warning means at least
   two slots had missing snapshots, malformed JSON, duplicate keys, oversized
   lines or a damaged BUILD. Compare individual captures on a known good
   connection. Keep the original decisions. For `BUILD_DAMAGED`, check the
   raw log for joined messages and review any independent errors before
   repeating. An SD mount error still needs investigation even if the
   firmware check stopped evaluation. For RETEST check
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
5. To combine new units and repeats, put `previous_batch = "../batch_ID"`
   inside each repeated `[[devices]]` block in the new file under
   `runs/configs/`. Use the directory containing the earlier
   `batch_summary.json`, relative to the config or absolute. Different slots
   may point to different directories. Leave new units unlinked. Check each
   slot and prior path with `batch --config runs/configs/pair.toml --dry-run`.
   Use the normal launch in step 3. Check `devices[].previous_batch` and
   `devices[].acceptance` in the final batch summary.

   For a single-slot repeat using a config without links, substitute the
   previous batch directory and the exact slot name from its report.
   Keep the model, MAC and mode unchanged.
   Match the duration except for a [sensor recovery repeat](#repeating-a-recovered-sensor-cycle).
   Confirm the current port and profile. For production, power down the unit,
   remove `--dry-run` and repeat step 3 for this slot.
   Review the linked reports together. Never combine partial windows.

```bash
uv run altruist-tester batch --config runs/configs/pair.toml \
  --previous-batch runs/batch_ID --retry-slot urban-010203040506 --wait-port --dry-run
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
Use one stand per directory. If two or more distinct confirmed devices had a
BROWNOUT decision on the same USB path, history flags the path for inspection.
Check the cable and power separately. A path can recur on different hosts.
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

History reads immediate child directories and skips nested workers and
captures without a mode. First PASS uses the earliest recorded outcome per
expected MAC within a model and mode. Conflicts and incomplete attempts
count in the denominator. A linked repeat whose original is missing cannot
count as first PASS. Planned slot minutes sum requested windows, including
interrupted attempts. They do not measure elapsed time or shipment rates.

## Configure Map checks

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

C6 Map sending prefers protobuf. An empty custom protobuf URL uses a
built-in endpoint. With both routes enabled, JSON is a fallback. A successful
protobuf send skips legacy JSON and its `[PAYLOAD]` metadata.

Legacy fallback cannot confirm CPS. A cloud `202` confirms HTTP acceptance.
Map visibility and chain finalization require separate end-to-end checks.

Aggregate `connectivity` and `datalog` thresholds are available only for
technical captures without a mode. Keep them separate from `route` and `mode`.
Do not mix the two formats in one profile.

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

For a 24-hour stability check, choose `soak`. Use the same full profiles
and identity checks as for production. Before leaving the stand unattended,
confirm evidence from a short run and check disk space. Choose a stable
port from `/dev/serial/by-id/` or `/dev/serial/by-path/`.

```bash
mkdir -p "$HOME/altruist-runs"
tmux new -s altruist-24h
```

Run **one** of the following inside the session. Substitute the stable
path for the example tty port and replace the MAC.

```bash
uv run altruist-tester run --mode soak \
  --port /dev/ttyACM0 --expected-mac 01:02:03:04:05:06 \
  --device-model urban --config configs/urban.example.toml \
  --output-dir "$HOME/altruist-runs"
```

```bash
uv run altruist-tester run --mode soak \
  --port /dev/ttyACM1 --expected-mac 01:02:03:04:05:07 \
  --device-model insight --config configs/insight.example.toml \
  --output-dir "$HOME/altruist-runs"
```

Add `--duration 48h` for the separate Insight VOC sample. A technical
burn-in without a stage decision uses `--duration 24h` in place of
`--mode soak`. When attaching to a running device, compare boot counters
and uptime across the USB open. Record resets separately from power cycles.

## Start a Multi-device Batch

For production, follow the [power-on sequence](#acceptance-on-the-stand).
For an overnight batch, generate a `soak` file instead. This example uses
three Urban and three Insight units. Use the actual labels and only include
a model's profile when that model is present. To use the same six slots for
production, generate a new file with `--mode production` and follow the
power-on sequence after previewing it.

```bash
mkdir -p runs/configs
uv run altruist-tester batch-generate --mode soak --output runs/configs/soak.toml \
  --output-dir "$HOME/altruist-runs" --baud 115200 \
  --urban-profile configs/urban.example.toml \
  --insight-profile configs/insight.example.toml \
  --urban-mac 01:02:03:04:05:06 --urban-mac 01:02:03:04:05:08 \
  --urban-mac 01:02:03:04:05:0A \
  --insight-mac 01:02:03:04:05:07 --insight-mac 01:02:03:04:05:09 \
  --insight-mac 01:02:03:04:05:0B
```

Generation matches connected USB identities and rejects missing/ambiguous matches,
duplicate MACs, and existing output files. Add `--dry-run` to review the TOML
without writing it. Neither generation nor preview opens serial ports.

MACs can use colons, hyphens or 12 hexadecimal digits. Slot names combine
the model and normalized MAC in lowercase. Within each model the generator
sorts devices by MAC. Verify the resulting names before using `--retry-slot`.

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
serial cannot meet the acceptance identity requirement. Use a manual
duration-only configuration for technical checks on those bridges.
The destination directory must already exist.

Preview the batch before starting it inside `tmux`.

```bash
uv run altruist-tester batch --config runs/configs/soak.toml --dry-run
uv run altruist-tester batch --config runs/configs/soak.toml \
  --wait-port --wait-port-timeout infinite
```

Acceptance modes require `expected_mac` for every slot. On a technical
batch without a mode, add `--require-expected-mac` to enforce the same
presence requirement. A dry run can show `UNVERIFIED` for an absent unit
or `MISMATCH`. Resolve a mismatch before capture. The worker checks the USB
serial before and immediately after opening the port. A later contradictory
UART identity also stops the slot.

Plug expected devices in at any pace. Each slot waits independently and receives
the full configured capture duration after its port opens. Other USB devices are
ignored. With infinite waiting, an absent device keeps the batch unfinished.
Ctrl+C/SIGTERM stops waiting and capturing workers and retains completed results.
Interrupted raw captures remain on disk but have not completed acceptance.
The tester does not reset devices or configure Wi-Fi. The default finite
wait is two minutes.

### Manual hub mapping

For a fixed hub, save this example as `runs/configs/stand.toml`.
Replace both paths and MACs. Use distinct slots, resolved ports and MACs.
Set each profile explicitly for mixed batches. A shared `[batch].device_config`
can supply a common profile for a homogeneous batch.

```toml
[batch]
mode = "production"
baud = 115200
output_dir = "runs"
wait_port = true
wait_port_timeout = "5m"

[[devices]]
slot = "slot-01"
model = "urban"
expected_mac = "01:02:03:04:05:06"
port = "/dev/serial/by-path/pci-0000:00:14.0-usb-0:1.2:1.0"
config = "../../configs/urban.example.toml"

[[devices]]
slot = "slot-02"
model = "insight"
expected_mac = "01:02:03:04:05:07"
port = "/dev/serial/by-path/pci-0000:00:14.0-usb-0:1.1:1.0"
config = "../../configs/insight.example.toml"
```

```bash
uv run altruist-tester batch --config runs/configs/stand.toml --dry-run
```

Check each mapping and substitute `runs/configs/stand.toml` for the
generated file in the [production procedure](#acceptance-on-the-stand).
A `--mode` argument must agree with the file and its duration.
The [MAC example](../configs/batch.mac.example.toml) and
[USB example](../configs/batch.usb.example.toml) default to 24-hour
technical captures. A port-only `batch --port` list also lacks the
per-slot identity information needed for acceptance.

### Monitor a batch

The interactive display refreshes about once a second. Enlarge a clipped
terminal or set `NO_COLOR=1` to disable color. Redirected output and
`TERM=dumb` use sequential updates. State changes can appear between the
periodic counters. Slots start independently, so there is no overall percentage.

| Display | Interpretation |
| --- | --- |
| `WAIT_PORT` | Waiting for this port. Check remaining time or `unlimited`. |
| `OPENING` | The worker is attempting to open the port. |
| `CAPTURE open=yes` | Capture has started. Watch bytes, silence, HEALTH and samples. |
| `STATUS AGE` | Age of the latest progress snapshot. A finished slot has no live age. |
| `wifi=OK` | The last HEALTH reported an association. IP readiness and delivery still need evidence. |
| `ERROR` or `INTERRUPTED` | Check the worker error or cancellation and retain the incomplete run. |

A green live cell indicates activity. Read the final decision, reason and
action in configuration order. Check `Report:` for the full findings and
`Artifacts:` for the worker directories.

For intermittent upload errors, check host time synchronization and the
reported `host receipt minus device (s)`. A positive value means the host
recorded a later second. Inspect individual `dev_metrics` timestamps in
`events.jsonl` around failed sends. Consider network time setup on the
device, whole-second rounding, USB buffering and host delays. Check the
service logs separately. The time difference cannot establish the cause
of an HTTP response or confirm delivery.

Each slot's `worker.progress.json` is a live status snapshot. It cannot
resume a run. A USB MAC mismatch, missing required USB identity or conflicting
UART identity stops that slot with exit 2. Neighboring slots continue.
`batch_report.txt` includes worker exit codes and available error reasons,
including expected/observed MAC. The reason comes from the failed run summary,
then an ERROR snapshot or a bounded stderr tail if no usable summary exists;
worker launch errors are also retained. Full worker stdout/stderr stay in the
slot directory. `batch_summary.json` exposes `worker_returncode` and
`worker_error` in `devices` and `device_results`.

Detach with `Ctrl-b` then `d`. Reattach with `tmux attach -t altruist-24h`
or the session name you used for the batch.

## Live Checks

Use the directory printed for **this** run. A shared output root can contain
several simultaneous captures. For a batch, each `devices/<slot>/` has
`worker.progress.json` and the worker's stdout and stderr logs. The nested
run directory holds the raw UART and measurement files. The final batch report
is available after the workers finish.

Watch elapsed time, bytes, samples and current silence. If the port stays
silent, check the selected path, cable, power, provisioning and any other
serial client. The tester parses complete lines. Trailing partial bytes
remain in `serial.log`. Avoid printing raw startup logs on shared terminals.

## After the Run

Open `batch_report.txt` for a batch or `report.txt` for one capture. Use
`batch_summary.json` or `summary.json` to inspect details. For each label,
check the [decision and next action](../README.md#reading-the-result).
Technical exit 0 includes warnings. Exit 1 indicates a technical failure.
Exit 2 takes precedence for configuration, identity, serial or worker errors.

## Expected First-run Outcomes

For a clean, full-profile run, look for fresh samples from each expected
physical sensor, stable runtime counters, no excessive silence and a
`PASS_CANDIDATE` technical verdict. A required Map route needs `confirmed`.
In production also check power-on evidence and the slot decision.
Investigate any WARN. It can require a repeat or a hold even with exit 0.
A missing or inconsistent worker summary can fail the batch despite the
worker returning 0. Check `summary_error` before attributing a fault.

In `batch_summary.json`, each slot counts once. A failed worker takes
precedence over a saved warning. The batch verdict is `FAIL` if any slot
fails, `WARN` if at least one warns and none fail, and `PASS_CANDIDATE`
if all pass. Check `acceptance_counts` separately. For an identity conflict,
compare `device_identity` and the USB and UART sources before attributing
any findings to the label.

## What to Save

Preserve the complete batch or run folder, including nested workers, raw
`serial.log`, `events.jsonl`, `samples.jsonl` and both report formats.
Keep the [unit record](unit-acceptance.md) outside generated files. For an
issue, share only reviewed and redacted excerpts. For UART diagnostics
start with [safe extraction](diagnostic-procedures.md#safe-extraction-without-devices).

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

Use the existing Urban/Insight profiles and expected-MAC guard. Versioned
UART v2 observations are required throughout capture. Inspect
`sensor_observations.source` for `serial_observation_v2` and require no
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

If the firmware reports `missing_debug_metric`, check its debug UART output
before replacing hardware. Insight SCD4x must report fresh CO₂, temperature
and humidity in each successful UART snapshot, even though only CO₂ is
published from SCD4x. For `invalid_numeric`, inspect both the reading and
the debug fields. Keep the failed attempt and repeat after correction.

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

For full Insight quick and production, check `measurement_coverage.gas_readings.valid`
for at least three fresh physical readings and `updated` for the separate
VOC calculation count. Check the driver, positive resistance, GAS_VALID
and HEAT_STAB. For `GAS_EVIDENCE_INCOMPLETE`, verify the debug build and
profile before repeating. With valid physical readings, `initial_wait`
alone requires no repeat in quick or production. Investigate later gaps independently.

For the separate VOC sample, run one Insight using the full profile and
`--mode soak --duration 48h`. Review initial waiting, fresh estimates and
later gaps. Soak requires three fresh calculations and can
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

For a 300 s interval, use the 16-minute `quick` default. This allows time
for three scheduled readings but cannot guarantee three valid measurements.
If coverage is insufficient, investigate timing and use a longer appropriate
mode or a separate technical capture. Never combine partial runs.

## Repeating a recovered sensor cycle

1. Look for `SENSOR_RECOVERY_RETEST` on a production slot. Match
   `acceptance.sensor_incident` to the device journal and
   `measurement_coverage.recovery`. One physical acquisition can affect
   multiple metrics or both BME680 channels. All affected channels need a
   recovery timestamp and three consecutive fresh readings within their
   timing limits. Only warnings explained by this cycle may remain.
2. Set `[batch]` to `mode = "production"` and `duration = "90m"`. Keep
   the required Map route and any selected sound check with the same
   threshold and a fresh cue. Point the slot's `previous_batch` at the
   original incident, or use the single-slot command with `--previous-batch`.
   Check the dry run,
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
