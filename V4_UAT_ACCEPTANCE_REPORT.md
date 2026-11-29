# Mapúa ParkPulse — V4 UAT acceptance report

**Branch:** `revision/camera-automated`  
**Date:** 2026-11-29  
**Working tree:** all A01–A10, V2-01–V2-09, V3-01–V3-04 and V4 changes remain **uncommitted**; no stash, reset, merge or push was performed.

## 1. Acceptance summary

Software-level acceptance is **PASS** for UAT-01 through UAT-08 and Sections 10–15. The full Python suite passes at **115 tests** (98 preserved baseline + 17 V4 regressions), the V4 worker CLI suite passes, schema v5 fresh/migration checks pass, and the original visual assets remain byte-identical.

This report does **not** claim physical printed-plate webcam validation, real barrier or crossing hardware, vehicle detection, or physical bay slot sensors. Recognition provenance, simulation and hardware remain explicitly separate. Live OCR evidence may authorize a *simulated* barrier and crossing; non-simulated crossing events remain rejected.

## 2. V4 resolution matrix

| Item | Finding / required correction | Resolution | Evidence |
|---|---|---|---|
| **UAT-01** | Active bay ownership could be overwritten by Admin correction, legacy state, opening verification, bay observations and discrepancy reconciliation; a lost reservation could leave a provisional second visit. | One ownership predicate (`active_visit_for_bay`) now guards entry, parking/exit confirmation, vacancy confirmation, hold cancellation, expiry recovery, legacy `POST /api/state`, `/api/admin/correction`, `/api/admin/opening`, `/api/admin/resolve-flag` and bay observations. A lost reservation deletes the provisional visit *before* any commit and emits one discrepancy. Admin corrections remain functional but cannot release or steal an owned bay. | `tests/test_uat_v4.py::test_uat01_ownership_survives_corrections_and_observations`; existing `test_legacy_admin_correction_settings_flags_and_pilot`; V3 concurrency/replay tests. |
| **UAT-02** | Availability was computed in several places and could treat held/disputed/blocked bays as assignable. | `_bay_availability_rows()` / `_bay_is_assignable()` define one contract used by public summary, Student dashboard/map, zone summaries, Gate, Admin overview/inventory, authorization and reports/exports. Confirmed occupied, held/reserved, disputed/unknown/blocked and vehicles-inside are distinguished from truly assignable bays. | `tests/test_uat_v4.py::test_uat02_single_availability_contract_across_consumers`; browser cross-system assertions. |
| **UAT-03** | Documented exit command omitted `--camera-type exit` and lane; transport failures and delivered server denials were conflated; effective device/role/lane was not visible. | Every documented worker command now declares role and lane; exit commands include `--camera-type exit --lane exit`. Worker prints effective **Device / Type / Lane** at startup, exits nonzero on malformed config/key/transport failure, and treats structured denials (including 409 `LANE_BUSY`) as delivered decisions. | `tests/test_vision_worker.py` CLI integration tests; manual CLI proof; `README_START_HERE.md`. |
| **UAT-04** | Operational camera events lacked mandatory authentication; key material could leak. | Every `/api/vision/event` requires `X-Camera-Key`; registration generates a secure key into gitignored `camera_keys.json`, only SHA-256 hashes are stored, listings redact hashes and sensitive config, and `provision_key` rotates keys. Keyless/wrong key → 401, correct key → 200, duplicate ID → 409, role mismatch → 400. | `tests/test_uat_v4.py::test_uat04_camera_events_require_secure_key_and_never_leak_it`; `git check-ignore camera_keys.json`. |
| **UAT-05** | Registry accepted impossible dates, partial-range inconsistencies, mismatched plates/stickers and duplicates. | Create/update validates calendar-valid ISO dates, ordered enrollment and sticker ranges, plate/sticker pairing, formats and uniqueness. A registry record remains distinct from a Student portal account. | `tests/test_uat_v4.py::test_uat05_registry_dates_vehicles_and_account_separation`. |
| **UAT-06** | Malformed `queue_bands`/booleans could be saved and later cause a `QUEUE_OBSERVATION` HTTP 500. | Settings are fully validated before commit; malformed values return controlled 4xx, previous settings remain unchanged, and observations continue to work. Explicit boolean representations such as `ON`/`OFF`/`true`/`false` normalize deterministically. | `tests/test_uat_v4.py::test_uat06_settings_validation_is_controlled_and_non_destructive`. |
| **UAT-07** | Exact camera-event replays could duplicate flags, samples, movements or mutations. | `BAY_OBSERVATION`, `QUEUE_OBSERVATION`, `CROSSING` and `TURN_AWAY` now perform early identity/provenance checks. Exact replays return the stored decision with `transportReplay`; conflicting identity reuse returns 409 without exposing another observation’s authorization. | `tests/test_uat_v4.py::test_uat07_non_plate_event_replays_and_conflicts`; V3 ack/cross recovery browser tests. |
| **UAT-08** | Student dashboard did not show the student’s own assignment or highlight its bay. | Compact **My parking assignment** panel shows plate, bay, zone, Reserved/Parked/Exiting state, assignment time and entry time; empty state clears automatically after exit. A narrow dashed overlay highlights the assigned bay in the existing SVG without altering `BASE_FLOOR_SVG`. | `tests/test_uat_v4.py::test_uat08_student_assignment_payload_and_automatic_clearing`; browser assignment display/overlay assertions. |
| **Section 10** | Gate kiosk needed automation-first presentation and honest worker status. | Lane, camera/detection status, latest plate, decision/denial reason, assigned bay/zone, simulated barrier and five-step workflow are visible. Manual/synthetic controls are labelled fallback; no fake camera feed is shown. Worker status is inferred from server decision history only. | `gate.html` `#automationPanel` / worker card; browser Gate assertions and screenshots. |
| **Section 11** | Admin screens needed desktop/laptop/mobile usability fixes. | Narrow filters/table scrolling, clear metric definitions, authoritative stale-record notes, honest empty states, modal focus/trap, toast roles, unsaved-input protection and mobile nav overflow handling were added without removing Admin sections. | `index.html` `#v4-app-extras`; browser Admin tab/viewport assertions and screenshots. |
| **Section 12** | Branding and historical artwork had to survive. | Original style blocks, `BASE_FLOOR_SVG`, `Basement_Map_Vector.svg` and `ParkPulse_V6_Flow_Board_Preview.png` remain byte-identical to the backup. FlowBoard still has 20 screens / 31 arrows and the historical Guard banner; `/guard` remains 410. | Byte comparison checks below; browser FlowBoard assertions. |
| **Sections 13–14** | Actual-app E2E and three-viewport evidence were required. | Playwright suite starts an isolated server/DB and drives homepage, Student, Gate, all Admin tabs, cross-system checks, real worker CLI entrance/exit and required screenshots at 1280×850, 1366×768 and 390×844, with console/network capture. | `tests/browser_smoke.js`; screenshots listed in §7. |
| **Section 15** | Handoff needed reproducible commands and honest limitations. | `README_START_HERE.md`, `PROGRESS.md`, `QA_SUMMARY.md` and this report were updated with corrected exit commands, provisioning, availability contract, V4 matrix, browser evidence and limitations. | §9 below and the updated docs. |

## 3. Exact changes by file

- **`server.py`** — authoritative availability helpers; bay-ownership guards across all domain and Admin paths; atomic rejection of lost reservation races; legacy-state correction protection; registry/settings validation; camera authentication/key provisioning/redaction; receipt ledger and early idempotency for non-plate events; single commit paths; body-drain fix so rejected POSTs return 403/415 instead of a TCP reset.
- **`vision_worker.py`** — effective role/lane resolution, startup Device/Type/Lane banner, fail-fast config errors, nonzero exit for transport/config failures, structured delivered denials, stable event identities and bounded retries.
- **`index.html`** — student assignment panel and SVG overlay; authoritative availability display; Admin metric wording, filters, empty states, modal focus, toast roles, draft preservation and mobile overflow handling. Original `<style>` block and `BASE_FLOOR_SVG` untouched; narrow additions appended in `#v4-app-extras`.
- **`gate.html`** — automation-first workflow strip/panel, decision and worker-status rendering, five-step progression, explicit simulation language and labelled fallback controls. Existing live auto-ack/auto-cross and retry/idempotency logic retained.
- **`demo_data.py` / `db_schema.py`** — secure camera-key generation, hash storage and schema v5 provenance/lifecycle tables with forward migration.
- **`tests/test_live_sync.py`** — preserved V1–V3 HTTP/API regressions.
- **`tests/test_vision_worker.py`** — preserved 52 baseline worker tests plus 10 V4 CLI/configuration tests (62 total).
- **`tests/test_uat_v4.py`** — new 7-test UAT matrix for UAT-01, -02, -04, -05, -06, -07 and -08.
- **`tests/browser_smoke.js`** — expanded Playwright UAT/E2E suite with viewports, screenshots, console/network capture, Admin tabs, assignment display, Gate automation checks and real worker CLI flows.
- **`README_START_HERE.md`, `PROGRESS.md`, `QA_SUMMARY.md`, `V4_UAT_ACCEPTANCE_REPORT.md`** — handoff, matrix and acceptance evidence.

## 4. Verification scenarios

- **UAT-01 reproduction:** an active `ABC1234` visit owns a bay; dedicated Admin correction, legacy full-state `available`, `BAY_OBSERVATION status=free`, opening verification and discrepancy reconciliation each fail to release or reassign it. A forced stale-candidate race denies `BAY_ASSIGNMENT_CONFLICT` and leaves zero provisional holds. `DEF5678` receives a different bay; both exits increment counters exactly once and release both bays.
- **UAT-02:** public `available`, legacy `bayCounts.assignable`, the number of `available` map values, zone free totals and post-entry/post-exit deltas agree. Exhausting assignable bays denies authorization without reserving a bay.
- **UAT-03:** real synthetic worker entrance and exit both exit `0` and print the effective device/type/lane. A contradictory `--camera-type exit --lane entrance` invocation exits `2` before any request. Structured denials are not retried as transport failures.
- **UAT-04:** new `CAM-UAT` gets a generated key; keyless/wrong-key events return 401, correct key 200, duplicate ID 409, bay-camera role mismatch 400; seeded camera operation works and listings contain neither hashes nor plaintext.
- **UAT-05:** invalid dates, reversed ranges, reversed sticker range, plate-only/sticker-only creates, bad formats and duplicates return 400/409; a valid registry record is not linked to a portal account; invalid partial updates do not mutate stored dates.
- **UAT-06:** malformed `queue_bands`, boolean and pilot settings return 400 and leave settings byte-for-byte unchanged; `QUEUE_OBSERVATION` still returns 200.
- **UAT-07:** exact replays of bay/queue/turn-away/crossing events return stored decisions with `transportReplay` and add no flag, sample, mutation or counter; conflicting identity reuse returns 409; a later legitimate observation with a fresh identity works.
- **UAT-08:** the student sees only their own hold/active visit; assignment panel and SVG overlay clear after exit.

## 5. Test counts and verification commands

| Check | Result |
|---|---|
| `python -m unittest discover -s tests -v` | **Ran 115 tests — OK** (four final runs: 19.3s, 21.4s, 19.3s, 18.7s) |
| `tests.test_live_sync` | 42 tests — OK |
| `tests.test_schema_migration` | 4 tests — OK |
| `tests.test_vision_worker` | 62 tests — OK |
| `tests.test_uat_v4` | 7 tests — OK |
| `python -m py_compile ...` | OK for server, schema, demo data, worker, seed/import and all test modules |
| Embedded JS `node --check` | OK for `index.html`, `gate.html`, `FlowBoard.html`, `StageBoard.html` |
| `git diff --check` | No whitespace errors (only benign LF→CRLF notices) |
| SQLite | Fresh DB schema v5, `integrity_check=ok`, zero foreign-key violations; checked-in DB schema v3 migrates forward without loss |
| Visual preservation | Original style blocks, `BASE_FLOOR_SVG`, SVG and preview PNG byte-identical to `20261129-150457` backup |

Baseline preservation: the original 98 tests were 42 live-sync/API + 4 schema + 52 worker. V4 added 17 regressions: 7 UAT HTTP/API tests and 10 worker CLI/configuration tests.

## 6. Console and network evidence

`tests/browser_smoke.js` was run independently after the agent handoff:

- `node --check tests/browser_smoke.js` → exit `0`.
- `node tests/browser_smoke.js` → exit `0`, final line: **PASS browser** with zero unexpected console/page/network failures.

Every Playwright page is watched for `console` errors, `pageerror`, HTTP responses with status ≥ 400 and `requestfailed`. The suite asserts each page’s issue list is empty. The only excluded responses are the deliberately injected transient failures used by the V3 recovery proofs: HTTP 500 on `/api/gate/ack` and `/api/gate/cross`, and HTTP 409 on `/api/gate/cross`. Those exclusions are path- and status-specific, not a blanket ignore. No server traceback, unexpected console error, page exception, failed request, or failed HTTP response was observed in the final run.

## 7. Screenshot evidence

Generated by the real standalone server and browser flows (the original `ParkPulse_V6_Flow_Board_Preview.png` is preserved baseline artwork, not new evidence):

| Viewport | Screenshots |
|---|---|
| **1280 × 850** | `homepage-1280x850.png`, `homepage-audit.png`, `student-before-1280x850.png`, `student-assigned-1280x850.png`, `gate-awaiting-1280x850.png`, `gate-approved-1280x850.png`, `gate-denied-1280x850.png`, `gate-audit.png`, `gate-live-audit.png`, `admin-overview-1280x850.png`, `admin-registry-1280x850.png`, `admin-discrepancies-1280x850.png`, `flowboard-audit.png` |
| **1366 × 768** | `admin-overview-1366x768.png` |
| **390 × 844** | `student-mobile-390x844.png`, `gate-mobile-390x844.png`, `admin-overview-390x844.png` |

The suite additionally asserts viewport dimensions and no horizontal overflow on the checked pages, and verifies the required visible elements rather than relying on screenshots alone.

## 8. Intentional refinements and preserved artifacts

**Intentional V4 refinements:** compact student assignment UI and narrow SVG ring; authoritative availability labels and source notes; Admin filters/scrolling/metric wording/draft protection; automation-first Gate panel and honest worker-status wording; role/lane CLI flags and banner; stricter validation, auth, ownership and replay handling.

**Unchanged / preserved:** Mapúa branding, colors, fonts, basement map artwork and bay IDs, zones, FlowBoard 20 screens/31 arrows, historical Guard artwork with retirement banner, Student and Admin portals, legacy `/api/state`, schema v5, and the original style blocks/SVG/preview byte comparisons above. No Guard account or live Guard route was restored.

## 9. Limitations and exact Windows PowerShell demo commands

**Not claimed:** physical printed-plate OCR validation, real webcam/hardware readiness on the owner’s machine, real barrier or crossing sensors, YOLO vehicle detection, or physical bay slot sensors. Browser and SQLite tests are software-level proof only.

```powershell
# Setup (use the short external dependency folder on this machine)
python --version
python -m pip install -r requirements-vision.txt
$env:PYTHONPATH = 'C:\ppvision'

# Demo data and server
python seed_demo.py
python server.py --host 127.0.0.1 --port 3000 --db parkpulse.db

# Entrance worker (correct role and lane)
$env:PYTHONPATH = 'C:\ppvision'
python vision_worker.py --source webcam:0 --paper-plate `
  --device-id CAM-ENTRANCE --camera-type entrance --lane entrance `
  --server http://127.0.0.1:3000 --paper-confirm-frames 2 --min-confidence 0.6

# Exit worker (corrected V4 command)
$env:PYTHONPATH = 'C:\ppvision'
python vision_worker.py --source webcam:0 --paper-plate `
  --device-id CAM-EXIT --camera-type exit --lane exit `
  --server http://127.0.0.1:3000 --paper-confirm-frames 2 --min-confidence 0.6

# Synthetic fallback exit, also with role and lane
python vision_worker.py --source synthetic --device-id CAM-EXIT `
  --camera-type exit --lane exit `
  --server http://127.0.0.1:3000 --plate ABC1234 --once

# Full software verification
python -m unittest discover -s tests -v
python -m unittest tests.test_uat_v4 tests.test_vision_worker -v
node --check tests/browser_smoke.js
node tests/browser_smoke.js
```

Demo credentials: Student `202600001` / `DemoStudent#26`; Administrator `admin.demo` / `DemoAdmin#26`. Camera keys are never printed or pasted; `camera_keys.json` is gitignored.
