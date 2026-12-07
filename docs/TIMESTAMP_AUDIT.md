# Timestamp and Replay Integrity Audit

**Status: audit complete. Findings verified against live MT5 and the cached
dataset. Live trading remains disabled.**

Conventions below were measured on 2026-12-07 against the connected demo
terminal (XAUUSD), not assumed.

## 1. The three timestamp conventions in MT5

| Source | API | Observed convention | Offset required |
|---|---|---|---|
| Ticks | `symbol_info_tick` | **broker-local, UTC+2** | **+120 min subtracted** |
| Bars (recent window) | `copy_rates_from_pos` (used by `Mt5Feed.get_bars`) | **broker-local, UTC+2** | **+120 min subtracted** |
| Bars (historical range) | `copy_rates_from` / `copy_rates_range` | **UTC already** | none — applying the offset would corrupt |

Measured side by side in the same process:

```
copy_rates_from_pos(0,5)  -> 08:45, 09:00, 09:15, 09:30, 09:45   (broker-local)
copy_rates_from(now,5)    -> 06:45, 07:00, 07:15, 07:30, 07:45   (UTC)
copy_rates_range(last5)   -> 06:45, 07:00, 07:15, 07:30, 07:45   (UTC)
```

`Mt5Feed.get_bars` uses `copy_rates_from_pos` and subtracts the configured
offset, which is why its output reads 06:45–07:45 (correct UTC). **Any new code
that switches to `copy_rates_from`/`copy_rates_range` must not apply the
offset** — that hazard is now the reason `Mt5Feed.from_config` centralises it.

Economic calendar (FRED): timestamps are UTC by construction; verified
`US Employment Situation 2026-12-04T13:30:00+00:00`, and FOMC releases at
19:00 UTC, both consistent with the real release times.

## 2. Daylight saving: the offset does not vary

The config carries a fixed `broker_timestamp_offset_minutes: 120`, measured once
on 2026-11-02. If the broker observed DST, that offset would be wrong for half
the year and would mis-date bars by an hour.

Verified by comparing the cached dataset (built via `copy_rates_from_pos` minus
a fixed 120 minutes) against raw UTC bars from `copy_rates_range`:

| Probe date | Season | Result |
|---|---|---|
| 2026-12-03 | winter | **MATCH at UTC** |
| 2026-07-15 | summer | **MATCH at UTC** |
| 2026-03-12 | spring | **MATCH at UTC** |
| 2025-11-12 | autumn | **MATCH at UTC** |
| 2025-07-15 | summer | **MATCH at UTC** |

Probe-bar OHLC identical to raw MT5 in every season, so this broker's offset is a
**constant +120 minutes with no DST transition**. Residual risk: this holds for
the broker/server currently connected. A different broker or server would need
re-measurement, which is why the offset is a config value rather than a
hardcoded constant.

## 3. The cached research dataset is on UTC

Bar at 2026-12-03T12:00Z, cache vs raw MT5 (UTC semantics):

```
cache : [3698.69, 3724.65, 3697.48, 3714.75]
raw   : [3698.69, 3724.65, 3697.48, 3714.75]
```

Identical. The 99,999-bar dataset is therefore **not** shifted, and the session,
day-of-week, broker-day and calendar-blocking findings that depend on bar times
remain valid. Had the sign or magnitude been wrong, every one of those studies
would have been measuring a two-hour displacement — this check was not run
before, and it now is.

## 4. What this audit changed

1. **`Mt5Feed.from_config(config, ...)`** centralises construction so the offset
   is derived from config at every entry point instead of being dropped at a call
   site (the forward-test bug in §5 of `VALIDATION_REPORT.md`).
2. **Bars and ticks are documented as different conventions** in the audit above,
   with the API named, so the offset is not applied to a UTC-returning API.
3. **A regression test** asserts every `src/` and `scripts/` `Mt5Feed(...)`
   construction carries the offset, so a new call site cannot silently drop it.
4. Original raw timestamps are preserved in the diagnostic scripts and can be
   re-derived from `copy_rates_range`; no raw value is overwritten in place.

## 5. Residual risks, stated plainly

- The offset is a single configured constant. If the broker changes its server
  timezone, or a different server is used, the constant must be re-measured
  before trusting bar times. Nothing in the system detects that automatically.
- DST was verified only for the currently connected broker across 2025–2026.
  Earlier years (2022–2024) could not be re-fetched because the broker no longer
  retains that history, so the verification rests on the seasons that are
  testable today.
- Ticks are the only live path. Bars are cached research data, so a live
  bar-reading path has not been exercised against the offset under load.