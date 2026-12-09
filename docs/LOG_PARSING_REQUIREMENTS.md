# LogMon log parsing requirements

For anything that reads LogMon output: the PC version, export tools, scripts.
MUST = required for a correct import. SHOULD = expected unless there is a reason.

## 1. What a session is

A session is one folder: `<out>/<project>/sessions/<session_id>/`.

| File | Content |
|---|---|
| `session.json` | `session_id`, `name`, `state` (`active`, `paused`, `ended`, `recoverable`), `started_at`, `updated_at`, `ended_at` |
| `telemetry.sqlite3` | All records (SQLite, WAL mode): table `telemetry_v3`, and `i2c_blocks` from schema `5-blocks`. The durable source of truth |
| `export_<kind>.csv` | Optional CSV exports (`logmon export RUN_DIR --kind ...`) |
| `raw.log`, `*.csv`, `*.jsonl`, `by_type/` | Only with `--forensic-log`; never required for import |

1. A parser MUST treat `telemetry.sqlite3` as the source and read it read-only (`mode=ro`). It MUST work on a
   session that is still being written (`active`) or was killed (`recoverable`).
2. A parser MUST read `session_meta` (key/value): `schema_version`, `tz`, `started_at`, `source`, `state`.
   It MUST refuse a `schema_version` it does not know, and MUST ignore unknown record kinds and unknown fields.
3. A parser SHOULD ignore a trailing WAL it cannot read rather than fail the whole import.

## 2. Table `telemetry_v3`

| Column | Meaning |
|---|---|
| `id` | Insert order. Parse in `id` order; this is the only total order |
| `kind` | Record type (section 3) |
| `received_at` | Pi-local ISO 8601 time **with UTC offset**, ms precision, e.g. `2026-10-26T16:07:45.438+04:00`. Schema `4-packed`: empty when the payload has `ts` (same instant, same offset) |
| `received_ms` | Same instant, Unix epoch ms (UTC). Use this for arithmetic |
| `log_clock_s`, `boot_id`, `seq`, `utc_ms` | UART fields (MCU log clock, boot, MCU sequence, MCU UTC ms). Null for I2C |
| `payload_blob` | Schema `3-compact`: `zlib.compress(UTF-8 JSON object)`. Schema `4-packed`: see below |

`schema_version` is `5-blocks` for new sessions, `4-packed` and `3-compact` for sessions written before it (a
resumed session keeps its version). `logmon/codec.py` is the reference decoder (standard library only); a parser
SHOULD copy it rather than reimplement the layouts below.

- `3-compact` / `4-packed`: every record is a `telemetry_v3` row. In `4-packed` the first byte of `payload_blob`
  names the format: `0x01` packed binary (fast `i2c` rows), `0x02` JSON deflated with a preset dictionary, anything
  else a plain zlib stream. `codec.decode(blob)` returns the JSON object in every case.
- `5-blocks`: `i2c` records are **not** in `telemetry_v3`. They are in table `i2c_blocks` (`id`, `n` rows,
  `seq0`/`seq1` first and last `seq`, `t0_ms`/`t1_ms` first and last time in Unix ms, `data`). `codec.decode_block(data)`
  returns the block's `i2c` JSON objects (section 5) in stored order; blocks are read in `id` order. The newest block
  is rewritten while it fills (up to 512 rows), so read `n` and `data` from one query. All other kinds (`i2c_event`,
  `i2c_control`, UART records) stay in `telemetry_v3` as in `4-packed`. There is no per-row `received_ms` for
  `i2c`; use the row's `ts`.

4. A parser MUST decode every payload (`codec.decode`) and MUST skip (and count) a payload that fails to
   decode instead of aborting.
5. Legacy table `telemetry` (`payload_json` text, no blob) MAY exist in old runs; read it only if `telemetry_v3`
   is absent or empty.
6. Times: a parser MUST NOT assume UTC from a string without an offset. It MUST convert with the offset, and
   SHOULD present both the Pi-local and UTC time. The Pi clock is only as good as its NTP sync: if the session
   metadata or MCU `utc_valid` says time was not valid, flag the span rather than trusting it.

## 3. Record kinds

| `kind` | Origin | Meaning |
|---|---|---|
| `sample`, `health`, `flow`, `incident`, `parse_error` | UART (MCU) | Existing grammar, see section 4 |
| `i2c` | MAX17332 over I2C | One measurement row, section 5 |
| `i2c_event` | I2C source | Source state change, section 6 |

## 4. UART records (unchanged)

Wire grammar: `TOKEN,key=value,...` anywhere in a (Zephyr) log line. Tokens: `UART_PROTOCOL_V1`, `UART_META_V1`,
`UART_BAT_V1`, `UART_REG_V1`, `MCU_HEALTH_V1`, `MCU_FLOW_V1`, `MCU_PREVIOUS_SNAPSHOT_V1`, `MCU_CRASH_V1`,
`MCU_FLOW_PREV_V1`, `MCU_SCHED_PREV_V1`, `THREAD_HEALTH_V1`, `MODULE_HEALTH`, `RAM_HEALTH`, `MODEM_LOCAL_STATUS`.

7. Values: decimal int, `0x` hex int, or float; a malformed number becomes null plus an error, never 0.
8. Strip ANSI colour codes and the host/Zephyr time prefix before matching; keep the original line elsewhere.
9. `boot_id` is text (`[0-9A-Za-z_-]{1,32}`); a `seq` is only unique within one `boot_id`.
10. A sample is complete only when its five records (META, BAT1, REG1, BAT2, REG2) arrived for the same `seq`
    within the group timeout; incomplete groups are logged as incidents, not as samples.
11. Units come from the field name: `vcell_mv`, `current_ma`, `avg_current_ma`, `soc_x100` (percent x 100),
    `temp_c_x100` (degC x 100), `cycles_x100`, `pckp_mv`. Raw register words (`REG_WORDS`) are 16-bit values.
12. Exact field lists: `SAMPLE_FIELDS`, `HEALTH_FIELDS`, `FLOW_FIELDS`, `INCIDENT_FIELDS` in `logmon/sink.py` and
    `logmon/exporting.py`.

## 5. `i2c` records

JSON object, `v` = 1. Field names carry the unit. A field that is absent was not read in this row; `null` means
it was read and is not valid.

| Field | Type | Unit | Present |
|---|---|---|---|
| `v` | int | - | always (schema version, 1) |
| `device` | text | - | always; `bat1` ... `batN`: which monitored BMS (no fixed limit). Order = order of `--target`, or lowest bus/address first in the GUI |
| `bus`, `address` | int, text | - | always; Linux bus number and 7-bit address (`"0x36"`) of that device |
| `seq` | int | - | always; 1, 2, 3... **shared by all devices** in the session, continues after a resume; only stored rows are numbered |
| `ts` | text | - | always; Pi-local ISO 8601 with offset, ms (same instant as `received_at`) |
| `source` | text | - | always, `max17332_i2c` |
| `voltage_v`, `current_a`, `temperature_c`, `soc_pct` | float or null | V, A, degC, % | always |
| `current_ua`, `avg_current_ua`, `current_rep_ua` | float or null | uA | always; higher-precision current values for low-current analysis |
| `fault_flags` | int | raw Status register | always |
| `alerts` | list of text | - | only when an alert bit is set |
| `quality` | list of text | - | always, see below |
| `repeat` | int | count | when identical readings were suppressed since the previous stored row |
| `avg_current_a`, `current_rep_a` | numbers or null | A | always; BMS averaged and low-noise reported current |
| `rsense_mohm`, `avg_voltage_v`, `avg_temperature_c`, `voltage_rep_v`, `rep_cap_mah`, `full_cap_mah`, `tte_s`, `ttf_s`, `cycles_raw`, `age_pct`, `chg_stat`, `prot_status`, `prot_alrt`, `fprot_stat`, `nbatt_status` | numbers or null | see `docs/MAX17332_REGISTERS.md` | slow rows only (every `i2c_slow_every` samples) |
| `raw_registers` | object `"0xADR": raw` | raw 16-bit | only with `--i2c-raw` |

Sign convention: `current_a` negative = discharge, positive = charge.

13. With two batteries, group rows by `device` before any per-battery processing (suppression, gaps and statistics
    are per device). Never merge `bat1` and `bat2`. `device` is not the UART battery number; the mapping to UART
    `BAT1`/`BAT2` is a site decision and must be configured, not assumed.
13a. Missing means missing: a parser MUST NOT turn `null` or an absent field into 0.
14. `quality` is `["valid"]` or a list of flags. Flags: `por` (gauge reset, values not yet trustworthy),
    `bad_read:<field>` (0xFFFF read, field is null), `out_of_range:<field>`, `slow_unavailable`,
    `rsense_from_config` (current/capacity scaled with the configured resistor), `unexpected_device`.
    A parser MUST keep rows with flags but SHOULD exclude them from statistics by default (it MUST NOT drop them).
    A row without `valid` is not a fully good reading.
15. Suppression (per device): an unchanged reading is not stored again until the keepalive (default 30 s). `repeat = n` on the
    next row means n identical samples were skipped. To rebuild a time series at the sample rate, hold the previous
    value for `n` intervals; to plot, hold it until the next row. `seq` gaps are therefore **not** data loss.
16. Slow rows are never suppressed. Fast-only rows do not carry slow fields; carry the last slow value forward only
    if the consumer needs it, and label it as stale.
17. Cross-check with UART (`both` mode): match on time (`received_ms`), not on `seq`. Convert units first
    (V to mV, A to mA, % to x100). Do not merge or overwrite; keep both sources.

## 6. `i2c_event` records

Fields: `v`, `source`, `device`, `bus`, `address`, `event` (`error`, `down`, `recovered`), `state` (`retrying`, `down`, `ok`), `failures`,
`ts`, optional `error` text.

18. Per device: a span from a `down` (or first `error`) to the next `recovered` is a **gap with a cause**, not missing
    data to interpolate. A parser MUST NOT fill it. If the session ends before `recovered`, the gap runs to the end.
19. Events are written immediately; data rows are committed about once a second (`flush_interval_s`). After a
    power loss, up to that interval of rows may be missing; the parser SHOULD report the last `received_ms`.

## 7. Export CSV

`logmon export RUN_DIR --kind samples|health|flow|incidents|i2c|i2c_events|all [--split]`

20. UTF-8 with BOM, header row, one row per record, empty cell for null, nested values as JSON text.
    `--split` writes parts of 1,000,000 rows (`_part2`, ...). A parser MUST read all parts in order.
21. Header names are the field names in section 5 (`logmon/exporting.py`); new columns may be appended, so read
    by name, never by position.

## 8. Required behaviour and tests

A conforming parser MUST pass these cases (the files can be produced by LogMon itself):

1. Session still `active` and being written: import succeeds and stops at the last committed row.
2. `paused`, then continued: `seq` keeps increasing and no `i2c` row is lost or duplicated.
3. Killed session (`state = active` after a crash): treated as `recoverable`.
4. Rows with `por`, `bad_read:*`, `out_of_range:*`: kept, flagged, excluded from default statistics.
5. Suppressed run (`repeat > 0`): time series rebuilt correctly.
6. `down` then `recovered`: gap reported, not filled.
7. Unknown `kind`, unknown field, unknown `schema_version` (the last must be refused with a clear message).
8. Session in another time zone than the PC: instants still correct (use the offset or `received_ms`).
9. Corrupt payload blob: counted and skipped.

## 9. Compatibility rules

- Adding a field or a record kind does not change `v`. Renaming a field, changing a unit or a sign changes `v`.
- Schema v1 is **provisional** until the PC parser has been run against real MAX17332 logs; freeze it after that.
