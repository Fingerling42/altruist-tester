# Altruist · Unit acceptance record

Keep one copy per labeled unit outside the generated capture folders. Link it
to the label in the production records. Use the [stand procedure](raspberry-pi-24h-runbook.md#acceptance-on-the-stand).
Mark each applicable check OK, open or failed. Explain any omission.
Do not record passwords, tokens, private keys or raw logs here.

| Unit | Record |
| --- | --- |
| Product serial / public QR reference · full MAC | |
| Model · enclosure · board revision · fitted options | |
| Batch · date (UTC) · stand · hub port · cable | |
| Approved product specification and release reference | |

## Before production

- [ ] Label, USB MAC, configured slot and actual model agree. Case closes
  correctly. Connector is seated, USB-C works both ways, openings are clear.
- [ ] Urban tube and SDS011 fan checked. Insight card and display checked if fitted.
- [ ] Record initial identity, calibration, ownership and registration **status**
  using the authorized unit record. Confirm the procedure preserves required data.

## Capture and review

Verify the USB identity, disconnect power, start production with
`--wait-port` and apply power when the slot shows `WAIT_PORT`. Use a
batch even for one unit to support linked repeats. Run
`uv run altruist-tester history --mac FULL_MAC --runs-dir runs` with the
label MAC and each actual output root. Record every attempt, including
incomplete captures. For linked repeats use the **batch slot decision**.

| UTC · mode · duration | Slot · report path | Debug BUILD · tester version · profile | Verdict · decision · reason · follow-up |
| --- | --- | --- | --- |
| | | | |
| | | | |

- [ ] Match BOOT, HEALTH, BUILD, MAC, full profile and required sensor coverage.
  Review interruptions and earlier failures. Document the fix and retest.
- [ ] For `SENSOR_RECOVERY_RETEST`, record the sensor, failed cycle, recovery
  and the linked 90-minute production result. Verify `SENSOR_RECOVERY_CLEARED`
  in the batch report. If interrupted, [link the next full repeat to the
  original incident](raspberry-pi-24h-runbook.md#repeating-a-recovered-sensor-cycle).
  Review prior HOLD and FAIL decisions separately.
- [ ] Urban microphone — record full-profile block and level checks, plus any
  [controlled sound test](raspberry-pi-24h-runbook.md#urban-sound-check).
  For sound, record position, source, volume, actual playback times, minimum
  rise and all three medians from `measurement_coverage.sound`. Check SDS pauses.
  A probe-only profile cannot pass production. Numeric levels alone cannot
  verify the opening.
- [ ] Insight — record at least three fresh valid gas readings. Note new VOC
  calculations and initial waiting separately. Initial waiting alone is
  acceptable in quick and production.
  Check several actual screen updates against current readings after a timeout.
- [ ] Fitted card — compare a new CSV row per required sensor to this run.
  Record readback and persistence after a safe power cycle separately.
  Preserve files. If necessary repeat with a known good card and record both.
- [ ] Wi-Fi and local device ID match. Record the selected Map route, mode
  and result. Verify a Legacy POST attempt or a matched CPS HTTP success
  when required. Keep optional misses and datalog errors for diagnostics.
- [ ] If comparing [peers](raspberry-pi-24h-runbook.md#comparing-units),
  record slots, positions, warmup, metric, matched rounds and signed
  difference. After a swap, record whether the difference followed the unit.

## Release and first start

- [ ] Approved release BUILD, channel, target and MAC after a real restart —
  record actual values ______________________. Check the user-facing startup
  and reconnection behavior specified for this model.
- [ ] Verify buttons, indicators and display where fitted. Check updated local
  readings in the intended user interface. Keep debug and release checks separate.
- [ ] Verify retained device identity, required keys and calibrations. Check
  intended owner **and** automatic registration mode separately. Confirm
  bench credentials and bindings are absent and card contents are approved.
  Avoid blanket resets. If the required final state is unknown, hold the unit.

| Final review | Evidence or open item |
| --- | --- |
| Earlier holds, failures and repeat outcomes | |
| Remaining checks, exceptions and next action | |

**Manual disposition and date** _____________________________________________

Keep the unit on hold while required checks or the approved criteria are missing.
A tester PASS describes one capture only.
