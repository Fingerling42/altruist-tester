# Altruist Tester

Test assembled **Altruist Urban and Insight (ESP32-C6)** devices over USB.
Run one unit or a mixed batch on a Linux host. The tester records serial
output, checks sensor readings and device health, and recommends the next
action for each unit.

**For production, verify the USB identity, then disconnect power.**
Start the tester, wait for `WAIT_PORT`, then apply power.
Use a batch even for one unit if you need to link a later retest.

[Quick start](#quick-start) · [Production batch](#production-batch) ·
[Decisions](#reading-the-result) · [Retesting](#retesting) ·
[Stand procedure](docs/raspberry-pi-24h-runbook.md#acceptance-on-the-stand) ·
[Unit record](docs/unit-acceptance.md)

## Requirements

- Python 3.12 or newer, [uv](https://docs.astral.sh/uv/) and serial port access.
- A USB data cable per unit. For a batch, use a powered hub with labeled ports.
- **Debug firmware** with UART `_observations` version 2, periodic `[HEALTH]`
  and a known `[BUILD]` revision. The publication channel (`stable` or `testing`)
  does not select the build profile. A release image cannot supply acceptance readings.
- Wi-Fi configured on the unit. Select the Map route and whether to require
  evidence before testing. The tester does not flash or provision devices.

## Quick start

From the tester repository, install the locked dependencies and list the
connected devices. Close serial monitors and Web Serial tabs first.

```bash
uv sync --locked
uv run altruist-tester ports
```

Match the USB serial to the full MAC on the label. Choose the model from the
unit itself. Replace the illustrative ports and MACs throughout this guide.
Check the [profile settings](#device-profiles) against the firmware.

**Urban** — screen the assembly with a 16-minute capture.

```bash
uv run altruist-tester run --mode quick --port /dev/ttyACM0 \
  --device-model urban --expected-mac 01:02:03:04:05:06 \
  --config configs/urban.example.toml
```

**Insight** — use the full gas-enabled profile.

```bash
uv run altruist-tester run --mode quick --port /dev/ttyACM1 \
  --device-model insight --expected-mac 01:02:03:04:05:07 \
  --config configs/insight.example.toml
```

Read the decision and reason on the console and in the run's `report.txt`.
Insight can pass quick during initial VOC warmup with at least three fresh
valid gas readings. Review the separate VOC calculation count in the report.

## Acceptance modes

| `--mode` | Default | Allowed | When to use it |
| --- | --- | --- | --- |
| `quick` | 16 min | 10–16 min | Screen an assembly or repair before production |
| `production` | 90 min | 60–90 min | Check each unit from power-on before final preparation |
| `soak` | 24 h | 24–72 h | Check stability on selected units |

Override the default with `--duration`, for example `--mode soak --duration 48h`.
Time waiting for USB is excluded. Shorter windows can leave too few fresh
measurements to evaluate timing. Modes preserve sensor limits and error budgets.

A run with only `--duration` performs technical checks **without an operator
decision**. It still needs a matching UART v2 profile for sensor readings.
Each acceptance mode requires an explicit model, profile and expected MAC.
A PASS requires a BUILD commit of 7–40 hexadecimal digits.

## Production batch

1. **Identify the devices while powered.** Check labels and USB identities
   with `ports`. Choose the matching full profiles and review `[uploads]`.
   Keep files with real MACs under the Git-ignored `runs/configs/` directory.
   Choose a new filename for each batch. Repeat the MAC option for each
   additional unit. For a single unit omit the other model's options.

```bash
mkdir -p runs/configs
uv run altruist-tester batch-generate --mode production \
  --output runs/configs/production.toml \
  --urban-profile configs/urban.example.toml --urban-mac 01:02:03:04:05:06 \
  --insight-profile configs/insight.example.toml --insight-mac 01:02:03:04:05:07
uv run altruist-tester batch --config runs/configs/production.toml --dry-run
```

2. **Check the preview.** Confirm the mode, 90-minute duration, output
   directory, slot, port, model, MAC, profile and Map check for each unit.
   Preview opens no serial ports. A configured MAC alone cannot verify a
   disconnected device. Resolve any `MISMATCH` and note the slot names.
3. **Disconnect power from the units.** Start the command below. When the
   slots show `WAIT_PORT`, power up the units. Each slot gets its own capture
   window. The default wait is two minutes. Use `--wait-port-timeout 5m`
   or `--wait-port-timeout infinite` if needed.

```bash
uv run altruist-tester batch --config runs/configs/production.toml --wait-port
```

4. **Read each slot's decision** in `batch_report.txt`. Verify
   `startup.status = power_on`. Production requires a matching BOOT and
   HEALTH with a power-on reset. A repeated BUILD can identify the image
   after a late connection but cannot recover a missed BOOT.
5. Keep the entire batch directory. Complete the [unit record](docs/unit-acceptance.md)
   for each label, including earlier attempts and checks on the final release image.

For fixed hub positions, use `/dev/serial/by-path/…` and set `expected_mac`,
`model` and `config` for every slot. Profile paths are relative to the batch
TOML. Relative `output_dir` paths start at the launch directory. See the
[stand configuration examples](docs/raspberry-pi-24h-runbook.md#start-a-multi-device-batch)
for offline generation, wait options and manual mapping.

## Reading the result

Read **DECISION** and the accompanying reason and action for the unit first.

| Decision | Next action |
| --- | --- |
| `PASS` | This stage passed. Complete remaining checks and final preparation. |
| `RETEST` | Resolve the missing evidence or interruption. Repeat this unit in a fresh capture. |
| `HOLD` | Keep the unit aside. Review the reported issue and previous attempts. |
| `FAIL` | Isolate the unit, preserve the evidence and investigate the failed criterion. |

The technical verdict (`PASS_CANDIDATE`, `WARN` or `FAIL`) describes the
capture. The tester checks sensor presence, ranges, flatlines, timing,
reboots, serial silence, crash messages and the selected Map route.
See the [check details](docs/sensor-log-patterns.md#technical-checks).

For example, damaged UART data can give technical FAIL and RETEST.
A linked repeat can give technical WARN and an operator FAIL if the same
sensor fails again. A batch total cannot tell you which unit needs attention.

**A stage PASS never authorizes shipment.** Verify the final release image,
first start, retained identity and settings, controls, connectivity, display
and supplied storage as applicable. `shipment_authorized` is always false.

## Device profiles

| Model | Full profile | Expected physical sensors |
| --- | --- | --- |
| Urban | [urban.example.toml](configs/urban.example.toml) | BME280 temperature, humidity and pressure, SDS particulate matter, ICS43434 noise |
| Insight | [insight.example.toml](configs/insight.example.toml) | SCD4x CO₂, temperature and humidity, BME680 environment and gas |

Start with a copy of the full profile. The examples assume a 30 s send
interval and a 300 s SDS interval where fitted. Check
`[observations.settings.SENSOR]` against the effective firmware settings.
Empty or mismatched settings stop a valid UART v2 capture with exit 2.
`--expect-sensor` and `--expect-metric` add expectations to a profile.
They cannot supply the [UART settings](docs/sensor-log-patterns.md#expected-effective-settings).

- **Urban** uses paired average and maximum noise measurements, audio block
  counts, gaps and complete 300 s active windows. To check a response to an
  external speaker, follow the [sound procedure](docs/raspberry-pi-24h-runbook.md#urban-sound-check)
  before adding `--sound-rise-db` to production. The operator supplies the sound.
- **Insight** needs gas enabled and at least three fresh valid physical
  readings. Quick and production allow the initial wait for VOC estimates.
  Soak requires three new VOC calculations. A separate 48-hour soak on a sample
  can run alongside production. See [gas evidence](docs/sensor-log-patterns.md#bme680-gas-measurements).
- **Probe-only firmware** can use the [Urban activity](configs/urban-activity.example.toml)
  or [Insight activity](configs/insight-activity.example.toml) profile for
  [limited checks](docs/raspberry-pi-24h-runbook.md#limited-activity-checks).
  Even a successful probe leaves a technical WARN and cannot give a stage PASS.

### Map checks

The examples use **optional Legacy**. Choose the route configured on the
device and the evidence required for this run. For example, to require CPS,
replace the existing `[uploads]` section in the device profile with this block.

```toml
[uploads]
route = "cps"
mode = "required"
```

| Route | Evidence when required |
| --- | --- |
| `legacy` (JSON/CSV) | One unambiguous Legacy POST attempt, even if the request fails |
| `cps` (protobuf) | An attempt and HTTP 200–208 success on the same CPS sequence |

Missing required evidence gives technical FAIL and normally HOLD. With
`optional` it appears as `unconfirmed` and does not by itself block acceptance.
`disabled` or an omitted section leaves diagnostics only. A successful Legacy
fallback cannot confirm CPS. Datalog errors do not affect stage acceptance.
Verify actual map visibility separately if needed.

## Reports and history

By default, results go under `runs/`. Use `run --output-dir` or set the
batch output directory during generation. Preserve the entire folder and
review it for sensitive information before sharing any excerpts.

| File | What to look for |
| --- | --- |
| `batch_report.txt` | Per-slot decision, action, worker errors and paths to device reports |
| `batch_summary.json` | `devices[].acceptance`, `acceptance_counts`, links to prior attempts and technical totals |
| `report.txt` and `summary.json` | One capture's identity, BUILD, startup, findings, `measurement_coverage` and `upload_health.map_check` |
| `serial.log` | Original UART bytes. Keep private and unchanged. |
| `events.jsonl` and `samples.jsonl` | Structured events and fresh sensor measurements |

Read the operator decisions first. For linked repeats each batch slot includes
its own previous attempt. The nested worker describes the current capture alone.
If BUILD contains another log tag, `BUILD_DAMAGED` blocks acceptance. Review
observed errors such as SD mount failures even when there is no sensor verdict.
A shared UART warning flags multiple affected slots. Check power, cables
and host capture before assigning a cause.

```bash
uv run altruist-tester history --mac 01:02:03:04:05:06 --runs-dir runs
uv run altruist-tester history --runs-dir runs
uv run altruist-tester batch-review runs/batch_ID
```

Replace `runs/batch_ID` with the actual directory. History searches one
output root for standalone mode runs and batch slots. Without a MAC it
summarizes attempts by model, mode, firmware and USB path. It flags brownouts
on the same USB path across different confirmed units. Keep histories from
different stands separate because USB paths can coincide. Review incomplete
entries before interpreting first-pass counts. Batch review compares events
across slots without changing verdicts. For matched environmental readings
see [comparing units](docs/raspberry-pi-24h-runbook.md#comparing-units).

## Retesting

Keep the previous directory intact. Use the same slot, mode, MAC, model and
duration, subject to the sensor recovery rule below.

**Mixed batch.** Add `previous_batch` inside each repeated `[[devices]]`
entry in the new TOML. Omit it for fresh slots. Each directory is relative
to the TOML file unless absolute. For example, in `runs/configs/production.toml`:

```toml
[[devices]]
slot = "urban-010203040506"
model = "urban"
port = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_01:02:03:04:05:06-if00"
expected_mac = "01:02:03:04:05:06"
config = "../../configs/urban.example.toml"
previous_batch = "../batch_ID"
```

Replace `batch_ID` with the actual directory. Run the normal
[production batch](#production-batch) preview. Verify each link and every
USB mapping. One invalid link stops the whole batch before capture.

**Single-slot command.** Use a config without any `previous_batch` entries.
Substitute the original batch directory and slot below.

```bash
uv run altruist-tester batch --config runs/configs/production.toml \
  --previous-batch runs/batch_ID --retry-slot urban-010203040506 --dry-run
```

Check the preview, then remove `--dry-run`. For production, repeat the
power-on procedure. A fresh standalone run cannot establish this link.

For `SENSOR_RECOVERY_RETEST`, link a **full 90-minute production repeat**
to the original incident, even if the first run was shorter. Keep the required
Map route and any selected sound check. Only `SENSOR_RECOVERY_CLEARED` in the
batch result closes that incident. An interrupted attempt cannot clear an
earlier HOLD or FAIL. Follow the [repeat procedure](docs/raspberry-pi-24h-runbook.md#repeating-a-recovered-sensor-cycle)
before acting on the result.

## Exit codes

| Code | `run` and `batch` |
| --- | --- |
| `0` | Completed without technical FAIL. Check each decision, including HOLD and RETEST. |
| `1` | At least one technical health check failed. |
| `2` | Usage, configuration, identity, serial or worker error. Check the affected slot first. |

For a batch, code 2 takes precedence over 1. The other slots can continue.
For `history`, exit 0 includes an empty search. An incomplete search returns 2
alongside any readable results.

## Documentation

- [Stand runbook](docs/raspberry-pi-24h-runbook.md) — setup, batch operation, long runs and troubleshooting.
- [Unit acceptance record](docs/unit-acceptance.md) — printable checks for one labeled device.
- [Sensor and UART reference](docs/sensor-log-patterns.md) — observation schema, timing, error budgets and transport evidence.
- [Diagnostic procedures](docs/diagnostic-procedures.md) — offline extraction, bounded UART and optional HTTP checks.

## Development

```bash
uv sync --locked --dev
uv run altruist-tester --help
uv run ruff check altruist_tester tests
uv run ruff format --check .
uv run python -B -m pytest -q -p no:cacheprovider
```
