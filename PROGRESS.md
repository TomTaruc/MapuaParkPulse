# Mapúa ParkPulse — Implementation Progress

Last updated: 2026-11-29

## Purpose

This file is the continuation record for the camera-automated ParkPulse prototype.
It records completed work, modified files, test results, remaining tasks, key
architectural decisions, and instructions for another AI model continuing the work.

## Safety / repository rules

- Do **not** commit or push to GitHub without explicit permission from the owner.
- Preserve the original concept, visual design, basement map, Student/Admin features,
  and all existing uncommitted/untracked work.
- A full local backup was created outside the repository before modifications;
  the machine-specific path is intentionally omitted from tracked documentation.
- Runtime data (`parkpulse.db`, `camera_keys.json`, `demo_plates.json`, `demo_assets/`)
  is generated and must not be committed.

## Approved scope

1. Students must be currently enrolled (status plus effective dates).
2. Registered license plate and valid sticker are required for approval.
3. Paper license plates are supported for the prototype; sticker validity is checked
   in the database without requiring a physical sticker scan.
4. Real webcam plate recognition uses YOLOv8 where applicable and OCR for the plate.
   Manual entry and synthetic detection are clearly labelled demonstration fallbacks.
5. Successful verification automatically assigns a free bay.
6. The simulated barrier raises after approval and lowers after simulated crossing.
7. Denied vehicles receive no bay and no barrier raise.
8. Simulated crossing/parking is clearly distinguished from real camera detection.
9. Guard is removed as a system user/operational actor. Physical guards only handle
   discrepancy checks; Admin records/resolves those checks.
10. Preserve Student/Admin UI: reports, analytics, maps, discrepancies, settings.
11. Free/open-source dependencies only.

## Phase status

| Phase | Description | Status |
|---|---|---|
| 0A | Runtime, bootstrap, schema, domain correctness | Complete |
| 0B | UI contract, Guard retirement, portal/FlowBoard | Complete |
| 1 | Vision worker + paper-plate demo | Complete |
| 2 | Simulated barrier + slot lifecycle | Complete |
| 3 | Admin registry/cameras/visits | Complete |
| 4 | QA, docs, CI, cleanup | Complete |
| 5 | Targeted V5 UAT corrections and layout polish | Complete (uncommitted) |

## Completed tasks

- [x] Full read-only assessment of the previous agent's work.
- [x] Local backup created before modifications.
- [x] Initial PROGRESS.md created.
- [x] Phase 0A: schema v3 migration (`events`/`gate_commands` source modes).
- [x] Phase 0A: shared demo bootstrap (`demo_data.py`) used by server and seeder.
- [x] Phase 0A: server rewritten around the SQLite domain with startup that no
      longer duplicates accounts.
- [x] Phase 0A: legacy read-only `GET /api/state` and admin-only compatibility
      `POST /api/state` adapter for existing Student/Admin UI mutations.
- [x] Phase 0A: enrollment + sticker + paper-plate authorization, denial auditing,
      optional sticker scan, pass consumption ordering.
- [x] Phase 0A: automatic bay assignment and simulated barrier raise/lower
      commands; auto-park on inward crossing; auto-release on outward crossing.
- [x] Phase 0A: camera API-key authentication and heartbeat handling.
- [x] Phase 0A: FK-safe demo reset restoring 20 occupied / 14 available.
- [x] Phase 0A: regression suite rewritten against the SQLite HTTP API (9 tests).
- [x] Phase 0A: `.gitignore` covers generated runtime data and demo assets.
- [x] Phase 0A: minimal UI fixes so reset uses `/api/admin/reset` and the retired
      Guard API no longer shows a false error.
- [x] Phase 0B: portal now advertises Student / Gate kiosk / Admin; no Guard card.
- [x] Phase 0B: FlowBoard keeps all 20 screens and 31 arrows, adds a historical
      Guard banner, historical lane label, and a Gate kiosk live overlay.
- [x] Phase 0B: Guard retired from `index.html` (role, login, tabs, views, APIs,
      demo account, start-shift/failure simulation); Admin still corrects bays.
- [x] Phase 0B: browser smoke test updated for two live roles + Gate kiosk.
- [x] Phase 1: vision worker rewritten around real webcam YOLOv8/OCR with optional
      plate-detector weights, configurable camera lanes, and camera credentials.
- [x] Phase 1: synthetic/replay/test/manual events are explicitly labelled
      `sourceMode` + `simulated=true`; live mode cannot be spoofed as simulated.
- [x] Phase 1: paper-plate normalization handles OCR ambiguity against the demo
      registry; optional QR sticker scan remains available.
- [x] Phase 1: 10 focused worker tests added.
- [x] Phase 2: `gate.html` created with the existing Mapúa visual language.
- [x] Phase 2: plate authorization, sticker optionality, assignment display,
      acknowledged simulated crossing with 3-second countdown, auto-park,
      exit release, barrier state and shared-count refresh.
- [x] Phase 2: denied vehicles stay locked out (no slot, no crossing, no raise).
- [x] Phase 2: FlowBoard live overlay switches to the real Gate kiosk page.
- [x] Phase 3: Admin Registry, Cameras and Visits tabs added with admin-only
      fetches and existing table/form styling (CSS untouched).
- [x] Phase 3: registry create/update, camera create/status update, and visit
      history display wired to the domain API.
- [x] Phase 4: CI compiles every Python module and parses embedded scripts for
      all dynamic pages, then runs both test suites.
- [x] Phase 4: README rewritten for the camera-automated workflow; attribution
      corrected (no SORT tracker; EasyOCR is Apache-2.0).
- [x] Phase 4: generated gate screenshot ignored; final QA passed.
- [x] Final audit: replay/test/manual/synthetic are all labelled simulated in
      the worker, server command views, gate kiosk and tests.
- [x] Final audit: camera API keys are generated locally with no key literals in
      tracked source; `--force` rotates them.
- [x] Final audit: Admin Settings exposes auto-park, auto-release and sticker-scan
      flags; simulation aid settings are regression-tested.
- [x] Final audit: QA_SUMMARY stale three-role section superseded; StageBoard's
      live Guard route removed while historical artwork is preserved.
- [x] Final audit: camera-key hashes use constant-time comparison; gate crossing
      preserves the authorized manual/synthetic source mode.

## Modified files

- `PROGRESS.md` (new)
- `db_schema.py` (new; schema v3 migration, new settings)
- `demo_data.py` (new; shared demo registry/bootstrap)
- `server.py` (domain server, legacy adapter, gate/camera endpoints)
- `seed_demo.py` (shared bootstrap, printable plates, Windows-safe output)
- `import_legacy.py` (DB path override support)
- `index.html` (legacy UI adapter, reset endpoint, Guard retirement)
- `portal.html` (Gate kiosk card, Guard removed from live-role copy)
- `FlowBoard.html` (historical banner/labels, Gate kiosk live overlay)
- `vision_worker.py` (new; camera observation pipeline with labelled fallbacks)
- `gate.html` (new; simulated gate kiosk in the existing design language)
- `requirements-vision.txt` (new; free/open-source vision dependencies)
- `tests/test_live_sync.py` (rewritten SQLite HTTP regression suite)
- `tests/test_vision_worker.py` (new; worker source-labelling tests)
- `tests/browser_smoke.js` (updated Guard-retirement browser regression)
- `tests/test_v5_uat.py` (new; V5-01 non-overlapping classification lifecycle)
- `QA_SUMMARY.md` (current camera-automated audit; old three-role audit superseded)
- `StageBoard.html` (live Guard route retired; historical artwork unchanged)
- `README_START_HERE.md` (camera-automated workflow guide)
- `ATTRIBUTION.md` (corrected third-party credits)
- `.github/workflows/sync-audit.yml` (full compile + both test suites)
- `.gitignore` (runtime data, demo assets, logs, QA screenshots)

## Test results

- `python -m py_compile` passes for all Python modules.
- Fresh bootstrap: 34 bays, 20 occupied / 14 available, 4 cameras, revision 1.
- `python -m unittest discover -s tests -v`: **24 tests, OK** (~6.5 s).
  (14 SQLite HTTP API tests + 10 vision-worker tests; added enrollment dates,
  sticker policy, simulation settings, source-mode and StageBoard regressions.)
- Embedded JavaScript parses for `index.html`, `FlowBoard.html`,
  `StageBoard.html` and `gate.html`; `portal.html` is static by design.
  `tests/browser_smoke.js` passes `node --check`.
- `node tests/browser_smoke.js` (Playwright Chromium): **PASS** — Home/Gate
  navigation, 20 nodes, 31 arrows, Guard retired, FlowBoard live kiosk, denied
  vehicle locked out, gate entry→park and exit→release reflected in Student,
  Admin registry create + cameras + visits + settings tabs, Admin 20→21, all views agree.
  Screenshots `homepage-audit.png`, `flowboard-audit.png`, `gate-audit.png`.
- Visual preservation: `index.html`, `portal.html` and `StageBoard.html`
  `<style>` blocks are byte-identical to the backup; `FlowBoard.html` `<style>`
  only appends `.historical-banner`; `Basement_Map_Vector.svg` is byte-identical.
- Phase 1 end-to-end: real server + `vision_worker.py --source synthetic
  --plate ABC1234 --once` produced an `ASSIGNED` response and a synthetic
  `raise` barrier command (`sourceMode=synthetic`, `simulated=true`).
- Manual API checks: login, legacy state read/write, stale revision 409, reset,
  adjustment, capacity guard, entry → ack → crossing → parking → exit → release,
  denied plates, camera key rejection/acceptance, live `PLATE_READ` approval.
- `seed_demo.py` and `seed_demo.py --force` run on Windows without encoding errors.

## Final phase verification

| Approved scope item | Verified by |
|---|---|
| Current enrollment, registered plate and valid sticker | SQLite API tests for status, effective dates, mismatch, expiry/revocation and paper plates without a scan |
| Paper plate accepted; sticker checked in DB | Gate entry tests and `gate.html` optional sticker field |
| Real webcam YOLOv8 + OCR; fallbacks labelled | Worker source/tests, `sourceMode` + `simulated` audit, synthetic end-to-end check |
| Auto-assign slot; raise on approval; lower on crossing | Gate lifecycle tests and Playwright entry/exit flow |
| Auto-park on entry and auto-release on exit; configurable | Simulation-aid setting tests and Admin Settings UI |
| Denied vehicles get no slot or raise | Denial tests and browser assertion for `ZZZ9999` |
| Simulated events never presented as live | `SIMULATED_SOURCE_MODES` in server and `SIMULATED_MODES` in worker; gate labels; replay regression |
| Guard retired as user/actor | `/guard` 410, no live Guard route, historical FlowBoard/StageBoard artwork only |
| Student/Admin reports, analytics, maps, flags, settings preserved | Legacy adapter tests, browser smoke, Admin registry/cameras/visits/settings tabs |
| Free/open-source dependencies only | `requirements-vision.txt` and `ATTRIBUTION.md` |

## Remaining tasks (pre-audit baseline — superseded)

- None in the original four-phase baseline. The A01–A10 correction cycle below
  supersedes this status.
- The owner must include all untracked source files when committing; CI references
  them. No commit, stash, push or GitHub action has been performed.

## Key architectural decisions

- Keep the new SQLite domain model and vision-worker scaffold; patch rather than
  revert the previous agent's uncommitted work.
- Keep the existing Student/Admin visual design. Add a read-only legacy view-model
  (`GET /api/state`) so the current UI can render live SQLite data, and rewire admin
  mutations to domain endpoints instead of full-state writes.
- Retire Guard as an operational role. Keep FlowBoard Guard artwork as historical
  reference with a clear banner.
- Paper-plate policy: plate is the primary credential; the linked sticker is verified
  in the registry. An optional sticker scan must match if supplied.
- Simulated barrier is a separate kiosk page. It clearly labels simulated crossing
  and parking confirmation.
- Prototype auto-confirms parking after simulated entry crossing and auto-releases
  the bay after simulated exit crossing. Both are configurable settings and clearly
  documented as simulation aids, not real sensors.
- The Gate kiosk and demo-plate lookup are intentionally unauthenticated for a
  classroom demonstration; the README warns against public exposure.
- Vision worker uses YOLOv8 vehicle detection + EasyOCR (optional YOLO plate
  detector). Synthetic/replay/test/manual modes are never presented as live camera
  readings; the server trusts the worker-supplied `sourceMode` for auditing.

## Continuation instructions

1. Read this file, then `README_START_HERE.md`, `server.py`, `db_schema.py`,
   `vision_worker.py`, `index.html`, `gate.html`, and `tests/`.
2. Run `python -m unittest discover -s tests -v` and `node tests/browser_smoke.js`.
3. All phases are complete; run the suites after any further change.
4. Update this file after every phase and before context compaction.
5. Do not commit or push without owner approval.

## Independent audit correction cycle (A01–A10)

### Stage A — baseline and reproduction evidence (2026-11-29)

Three read-only audits were run before implementation edits. Baseline evidence:

- Branch: `revision/camera-automated`; HEAD `0d8905d…`; 11 tracked files modified,
  10 untracked source files, no staged changes, no commit made.
- `git diff --check`: exit 0 (only CRLF/LF warnings on two LF files).
- Compile baseline: all Python modules passed `py_compile`.
- Test baseline: `python -m unittest discover -s tests -v` → **24 tests, OK**
  (6.650 s). Worker-only baseline → **11 tests, OK**; the earlier "10 tests"
  note was stale.
- Embedded JavaScript baseline: `index.html`, `FlowBoard.html`, `StageBoard.html`,
  `gate.html` and `tests/browser_smoke.js` parsed successfully.
- Dependency baseline with `$env:PYTHONPATH='C:\ppvision'`: cv2 5.1.0,
  numpy 2.4.6, torch 2.15.0+cpu, torchvision 0.29.2+cpu, ultralytics 8.4.220,
  easyocr 1.7.2. Webcam index 0 opens at 640×480; indexes 1–3 fail.
- Visual baseline: `Basement_Map_Vector.svg` and `ParkPulse_V6_Flow_Board_Preview.png`
  are byte-identical to the backup. `index.html`, `portal.html` and
  `StageBoard.html` style blocks are byte-identical; `FlowBoard.html` style
  block has one added `.historical-banner` rule (+150 bytes) and no other changes.

Confirmed defects:

- **A01:** `vision_worker.process_frame_entrance()` only calls OCR inside the
  `vehicle_bboxes()` loop, so a paper plate with zero YOLO detections is never
  read. No `--paper-plate`/ROI/stabilization CLI exists.
- **A02:** `normalize_plate()` gives registry matches 1.0, other valid plates
  0.5, and rewrites one-character O/0 or I/1 variants to registered plates.
  A confident unregistered plate is suppressed; registry membership biases OCR.
- **A03:** `/api/gate/state` exposes only descriptive fields. A camera-created
  hold cannot be acknowledged/crossed from an already-open kiosk; authorization
  lives only in page memory.
- **A04:** `/api/gate/cross` returns HTTP 200 with `{ok:false}` for logical
  failures, while `performCrossing()` reports success without checking `ok`.
  Failed crossing leaves `state.completed=true` and the button disabled.
- **A05:** Crossings do not require an acknowledged raise; duplicate acks emit
  duplicate `GATE_RAISE` events; exit-from-hold is accepted; `hold_timeout_seconds`
  has no expiry sweep; no CAS/revision guards transitions.
- **A06:** Synthetic bay observations are stored as `evidence: 'camera'`;
  inferred auto-parking/auto-release use camera labels; provenance columns in
  `events`/`gate_commands` were unused.
- **A07:** `/api/vision/event` authenticates only a subset of types; `TURN_AWAY`
  and unknown types mutate without a key. No device-role/lane checks;
  confidence, `observedAt`, `vehicleCount` and `simulated` are unvalidated;
  nonnumeric timestamps produce HTTP 500.
- **A08:** `gate.html` injects server-controlled values through `innerHTML`.
  `/api/gate/demo-plates` is public and exposes student names/stickers;
  `index.html` modal id/range fields are not escaped.
- **A09:** Default bind is `0.0.0.0`; gate mutations are unauthenticated;
  JSON bodies are parsed without `Content-Type` checks; `/api/health` exposes
  the absolute database path; POST `/api/state` accepts any signed-in role.

Stage A conclusion: every A01–A09 finding was reproduced deterministically.
A10 documentation gaps (PowerShell-only setup, printable-plate commands,
troubleshooting, provenance table, security limitations) were also confirmed.
No fix was claimed at this stage; implementation began only after this record.

### Stage B/C/D database groundwork

- `db_schema.py` moved to schema v4. Existing v3 databases gain event-provenance
  columns, gate-command lifecycle columns and the `gate_authorizations` table.
  The gate-command status index is created after migration because a v3 table
  has no `status` column when the DDL runs.
- `seed_default_settings()` added `authorization_ttl_seconds=180`.
- Verified a v3→v4 migration in a temporary SQLite file: version 4, authorization
  table present, all new columns present, `PRAGMA integrity_check=ok`,
  `foreign_key_check` empty.
- Verified `demo_assets/models/yolov8n.pt` loads successfully with Ultralytics
  (80 classes; 6,549,796 bytes; SHA-256
  `F59B3D833E2FF32E194B5BB8E08D211DC7C5BDF144B90D2C8412C47CCFC83B36`).
- `seed_demo.py` now emits an unregistered `ZZZ9999` printable plate for the
  server-denial demonstration; it is intentionally not added to the registry.
  Verified with an isolated `PARKPULSE_DB`: 10 students, 10 vehicles, 4 cameras,
  print sheet and `ZZZ9999.svg` generated successfully.
- README rewritten for exact Windows PowerShell commands. This machine has no
  `py` launcher, so `python` is the documented command; `$env:PYTHONPATH='C:\ppvision'`
  is set in every vision command. Backup absolute path removed from tracked docs.
- `index.html` modal identifiers and space labels now pass through `esc()`;
  the existing visual style blocks remain untouched.
- `requirements-vision.txt` documents that CPU `torch`/`torchvision` arrive
  through Ultralytics on this Windows machine; `.gitignore` and CI were expanded
  for generated assets, model weights, venvs, browser artifacts, syntax checks,
  docs checks and credential scanning.
- Added `tests/test_schema_migration.py` (3 tests) covering fresh v4 schema,
  v3→v4 forward migration with integrity/foreign-key checks, and the seeded
  authorization TTL; all 3 pass.

### Stage B — vision worker correction

- `vision_worker.py` gained a dedicated `--paper-plate` mode that performs OCR
  on validated camera/still frames without calling `vehicle_bboxes()` or YOLO.
  It supports `--paper-roi`, `--paper-confirm-frames`, `--min-confidence`,
  `--preview`, `--max-frames`, clean SIGINT and guaranteed capture release.
- `normalize_plate()` is now registry-independent. It preserves the recognized
  character sequence, validates plate shape, flags O/0 and I/1 alternatives,
  and never rewrites a plate to match the registry. Registry data is hint text
  only. Confident unregistered plates reach the server; low-confidence, empty
  and malformed text is rejected.
- `send_event()` now emits `eventId`, `source` and integer `observedAt`; source
  classification keeps webcam live, clip/video/still replay, and synthetic/
  manual/test simulated. Camera keys are never logged.
- Duplicate cooldown commits only after successful delivery; failed sends retry
  with the same `eventId`. Failed-open captures are released, live zero-frame
  runs fail closed, replay EOF terminates, and malformed config is controlled.
- `tests/test_vision_worker.py` expanded from 11 to **47 deterministic mocked
  tests**. Verified with `$env:PYTHONPATH='C:\ppvision'`:
  `python -m py_compile vision_worker.py tests\test_vision_worker.py` exit 0;
  `python -m unittest tests.test_vision_worker -v` → 47 tests, OK (0.435 s).
  These are mocked tests, not physical webcam/optical validation.
- Re-ran worker verification locally: compile exit 0; unittest log contains
  `Ran 47 tests`, `OK` (0.620 s), exit 0. `python vision_worker.py --help`
  confirms all documented paper/replay/synthetic flags.
- Re-checked visual preservation after the `index.html` escaping edit:
  `index.html`, `portal.html` and `StageBoard.html` `<style>` blocks remain
  byte-identical to the backup; `FlowBoard.html` still differs only by the
  `.historical-banner` rule; `Basement_Map_Vector.svg` is byte-identical.

### Stage C/D — server, kiosk and lifecycle hardening

- `server.py` now owns an authoritative authorization lifecycle backed by
  `gate_authorizations`. `/api/gate/state` exposes `authorization`, `canAck`,
  `canCross`, `stateVersion`, `authorizationHistory`, expiry, and a safe display
  object. Camera-created holds are actionable from an already-open kiosk.
- Gate transitions are legal and idempotent: repeated `eventId`/`requestId`,
  duplicate acks, and repeated crosses replay stored results without duplicate
  visits, bays, counters or events. Crossing requires a matching approved,
  unexpired, acknowledged authorization with correct lane, direction, and visit
  status. Exit-from-hold is rejected.
- Expired pending/acknowledged authorizations and commands are marked expired;
  stale holds time out and release bays. `authorization_ttl_seconds` was added to
  the admin settings allowlist and validated to 30–3600 seconds.
- `/api/vision/event` now authenticates every mutating event, validates event
  type, device role, lane, source/sourceMode/simulated consistency, `eventId`,
  integer `observedAt` skew, confidence, replay refs, and JSON content type.
  `TURN_AWAY` requires a camera key; unknown types return 400. `hmac.compare_digest`
  remains in use; camera keys and raw bodies are not logged.
- Evidence provenance is explicit and honest: live OCR, replay, synthetic,
  manual, simulated barrier/crossing, inferred parking/release, and real bay
  evidence are separate values. Inferred actions are never labelled camera
  observations.
- Default bind changed to `127.0.0.1`. Gate mutations and the demo-plate helper
  are loopback-only; `/api/gate/demo-plates` no longer returns full student
  names; `POST /api/state` requires admin; `/api/health` omits `DB_PATH`.
  Same-origin checks apply when `Origin`/`Referer` is present; no permissive CORS
  was added.
- `gate.html` was rewritten with `document.createElement`/`textContent` for all
  server data. It polls every 1.5 s, autosyncs camera decisions, separates
  acknowledge and crossing actions, sends `requestId`/`authorizationId`, cancels
  the 3 s countdown on lane change/expiry/error, and checks HTTP plus
  application-level success. No CSP meta tag was added because one inline script
  remains; safe DOM construction is used instead.
- `tests/test_live_sync.py` grew from 14 to 28 tests; `tests/browser_smoke.js`
  gained camera autosync, XSS-safe rendering, countdown cancellation, and honest
  ack/cross error assertions. Guard retirement and Student/Admin assertions were
  preserved.

### Stage E — full regression

- Compile: all Python modules including `tests/test_schema_migration.py` passed.
- Full suite with `$env:PYTHONPATH='C:\ppvision'`:
  `python -m unittest discover -s tests -v` → **78 tests, OK (10.206 s)**.
  Breakdown: 28 live-sync/API, 47 vision worker, 3 schema migration.
- Playwright: `node tests/browser_smoke.js` → exit 0, PASS. Final line confirms
  navigation, 20 nodes / 31 arrows, Guard retirement, entry/exit Student sync,
  Admin registry/cameras/visits/settings, camera autosync, safe text rendering,
  countdown cancel, honest ack/cross errors, and 20→21 consistency.
- Embedded JavaScript parsed for `index.html`, `FlowBoard.html`,
  `StageBoard.html`, and `gate.html`; `node --check tests/browser_smoke.js`
  passed.
- `git diff --check` exit 0 (only LF→CRLF warnings); YAML parse passed; tracked
  private-key/token scan found no matches.
- SQLite v4 fresh bootstrap and v3→v4 migration both passed with
  `integrity_check=ok` and `foreign_key_check=[]`.
- Visual preservation re-verified: `index.html`, `portal.html` and
  `StageBoard.html` style blocks byte-identical; `FlowBoard.html` differs only by
  `.historical-banner`; `Basement_Map_Vector.svg` and
  `ParkPulse_V6_Flow_Board_Preview.png` byte-identical.

### Stage F — handoff and acceptance

- Isolated `seed_demo.py` run verified 10 students, 10 vehicles, 4 cameras,
  printable sheet, and an unregistered `ZZZ9999.svg` plate.
- `demo_assets/models/yolov8n.pt` loads with Ultralytics (80 classes; SHA-256
  recorded in `QA_SUMMARY.md`).
- `README_START_HERE.md`, `QA_SUMMARY.md`, `ATTRIBUTION.md`, `.gitignore`, CI, and
  `requirements-vision.txt` were updated. `QA_SUMMARY.md` now contains the final
  A–G report.
- Software-level acceptance: **PASS**. Physical printed-plate webcam validation
  remains owner-dependent and is not claimed.
- Final repository state: no commit, stash, push, merge, or GitHub action was
  performed; no backup was overwritten. All untracked source files remain in the
  working tree and must be included when the owner commits.

## V2 correction cycle — live recognition / simulated lifecycle (2026-11-29)

The V2 pass continued from the A01–A10 baseline; no work was restarted or
discarded. A read-only harness at `C:\Users\motar\AppData\Local\Temp\pp_v2_repro.py`
reproduced V2-01, V2-03, V2-04, V2-05, V2-06 and V2-07 before edits. V2-08 and
V2-09 were confirmed from the clean-environment worker failures and worker
contract review. No commit, stash, reset, merge, push, backup overwrite, or
parallel file-modifying workstream was performed.

### V2 group G1 — V2-01/V2-02 provenance split and kiosk autosync

- Root cause: the plate-decision `simulated` flag was treated as permission to
  simulate the physical process. Live OCR approvals were excluded from the kiosk
  automation path, so the browser asserted that a live authorization could not
  be crossed and required a second manual authorization.
- `server.py` now separates recognition provenance (`sourceMode`, `source`,
  `evidenceType`, `recognitionSource`) from physical-process simulation
  (`barrierSimulated`, `simulated_crossing`, `inferred_parking`,
  `inferred_release`) in `attempt_entry()`, `confirm_entry_crossing()`,
  `confirm_parking()`, `confirm_exit_crossing()`, `_command_view()`,
  `record_authorization()`, `_authorization_view()`,
  `cross_with_authorization()` and `build_gate_state()`.
- `gate.html` gained `autoAdvanceLive()` with `autoAcked`/`autoCrossed` tracking.
  Live-source exclusions were removed; reset and lane changes clear automation
  state. A polling race that could replace the live-provenance status was fixed
  so the final UI still states that recognition was live OCR while barrier and
  crossing were simulated.
- Evidence: `test_live_camera_authorization_crosses_simulated_lifecycle`,
  `test_later_denial_does_not_hide_actionable_approval`,
  `test_cross_preserves_authorized_source_mode`, and the browser live lifecycle
  using authenticated `/api/vision/event` events with no `#authorizeBtn` use.
- Result: authenticated live camera entry now autosyncs, acknowledges, crosses
  in simulation, auto-parks, synchronizes Student/Admin, authorizes exit, crosses
  in simulation, and releases the bay.

### V2 group G2 — V2-03/V2-04 camera crossing and decision history

- Root cause: camera `CROSSING` events had no authoritative authorization
  binding, and a later denial could replace the last actionable approval in
  `build_gate_state()`. Actual crossing was unsupported but not explicitly
  rejected.
- `/api/vision/event` `CROSSING` now requires `authorizationId`, requires
  `simulated=true`, and routes through `cross_with_authorization()`. Non-simulated
  crossing returns `"Only simulated crossing is supported by this prototype"`.
- `build_gate_state()` separates `actionableAuthorization` (unexpired, uncrossed,
  pending/acknowledged approvals) from `lastPlateDecision` and
  `authorizationHistory`; crossed/expired decisions remain in history and the
  legacy `authorization` view.
- Evidence: camera lifecycle test, `test_later_denial_does_not_hide_actionable_approval`,
  and source/validation regressions.
- Result: later denials no longer hide an actionable approval; unsupported real
  crossing is explicitly rejected rather than left broken.

### V2 group G3 — V2-05/V2-06/V2-07 lane ownership, expiry and idempotency

- Root cause: simultaneous approvals could create two lane owners and two active
  raises; expiry could leave a stale raise/open barrier and a held bay; transport
  idempotency and domain repeats were conflated, so a new event ID for the same
  plate/lane could restart reservation or lose its own identity.
- Schema advanced forward to v5 with `gate_authorization_events`, lane-ownership
  indexes, and provenance/lifecycle columns. Fresh v5, v3→v5 and v4→v5 migrations
  pass with `integrity_check=ok` and `foreign_key_check=[]`.
- `_active_authorization()` and `_stored_authorization_response()` enforce one
  actionable approval per lane. Conflicting lane use and conflicting domain
  repeats are rejected safely; `LANE_BUSY` maps to HTTP 409 from both
  `/api/gate/authorize` and `/api/vision/event`.
- `_expire_gate_state()` now invalidates stale raise commands, records a
  completed recovery lower, cancels/retries affected holds, preserves unrelated
  state, and records `GATE_RECOVERY` once. `build_gate_state()` derives a closed
  barrier from a completed lower command.
- `record_authorization()` separates transport `requestId` replay from domain
  repeats, maps new event IDs to `gate_authorization_events`, rejects conflicting
  request-key reuse, validates provenance, and accepts `commit=False`.
- Atomic authorization/crossing boundaries use `commit=False` plus explicit
  commit at validated boundaries; `_reset_demo()` clears authorization events
  before authorizations.
- Evidence: `test_concurrent_authorizations_leave_one_lane_owner`,
  `test_expired_authorization_recovers_lane_idempotently`,
  `test_new_event_id_repeats_decision_without_new_reservation`,
  `test_conflicting_request_reuse_and_provenance_are_rejected`, duplicate
  event/request tests, and two failure-injection tests.
- Result: one lane owner, controlled 409 conflicts, deterministic expiry
  recovery, distinct repeat identity, and rollback of every write on injected
  mid-boundary failure.

### V2 group G4 — V2-08/V2-09 worker delivery and provenance

- Root cause: worker treated any `HTTPError` as delivery failure, so structured
  server decisions such as `{"ok": false, "reason": "LANE_BUSY"}` consumed
  retries and quarantine; retry bounds were not explicit. Caller-supplied
  provenance could contradict the worker's actual source, and a duplicate
  `recognition_source` argument could break `_issue_gate_command()`.
- `vision_worker.py` now has patchable optional imports and dependency-independent
  `FakeCV2`/`FakeCLAHE`/`FakeQRDetector`/`FakeResponse` substitutes.
  `_send_succeeded()`, `_delivery_response_from_error()`, `_delivery_attempts()`,
  `_retry_after()`, `max_delivery_attempts` and `delivery_retry_delay_s`
  separate delivery from authorization decisions. Bounded retries preserve one
  event ID per observation and quarantine after the limit.
- Worker-owned provenance is authoritative for `source`, `sourceMode`,
  `simulated`, `deviceId` and `observedAt`; only the caller `eventId` is preserved
  for transport idempotency. Camera keys are still never logged.
- Evidence: `test_domain_denial_is_delivered_and_commits_duplicate_cooldown`,
  `test_camera_auth_failure_is_not_treated_as_delivered`,
  `test_transport_failures_retry_with_bounded_event_identity`,
  `test_send_event_overwrites_contradictory_provenance`, and
  `test_conflicting_request_reuse_and_provenance_are_rejected`.
- Result: 51 worker tests pass without requiring optional vision packages to be
  installed. Clean-environment import failures no longer masquerade as product
  failures.

### V2 group G5 — browser, docs and final verification

- Replaced the contradictory browser assertion that a live authorization must
  not be simulated with a full authenticated live-camera entry/exit integration.
  The manual/replay path remains a separately labelled fallback and is never used
  to compensate a live decision.
- `PROGRESS.md`, `QA_SUMMARY.md`, `README_START_HERE.md` and `ATTRIBUTION.md` now
  record the V2 matrix, exact PowerShell validation commands, dependency/model
  verification, and the explicit physical-hardware limitation.
- Full Python suite: **91 tests, OK** (36 live-sync/API, 51 worker, 4 schema
  migration). Browser smoke: PASS. Final command results are recorded in
  `QA_SUMMARY.md`.
- Physical printed-plate webcam validation and actual barrier/crossing hardware
  remain owner-dependent and are not claimed.

## V3 correction cycle — idempotency, identity, provenance and kiosk recovery (2026-11-29)

Read-only reproduction preceded edits: `C:\Users\motar\AppData\Local\Temp\pp_v3_repro.py`
confirmed the original entrance replay after a completed exit, duplicate denied
retries, and missing/contradictory identity; the isolated browser harness
`pp_v3_browser_repro.js` confirmed a transient acknowledgement loss produced a
second crossing with a different request ID. No V2 work was restarted, no backup
was overwritten, and no commit, stash, reset, merge, push or GitHub action was
performed.

### V3-01 — early transport idempotency

- `server.py`: added `_prior_authorization_decision()` and
  `_replayed_authorization_response()`. `/api/vision/event` `PLATE_READ` and
  `/api/gate/authorize` now resolve `eventId`/`requestId` through
  `gate_authorizations` and `gate_authorization_events` **before**
  `attempt_entry()`, `attempt_exit()`, denial logging, bay reservation, gate
  commands, counters or any other domain mutation.
- An exact replay returns the stored decision with `transportReplay`,
  `replayEventId`, `duplicateOf` and the original domain data. A conflicting
  plate, device, lane, source mode, source or evidence type is rejected with a
  controlled HTTP 409 and cannot expose another device's authorization.
- New event IDs for the same active authorization remain domain repeats: they
  get their own `gate_authorization_events` mapping, replay the original
  decision, and never create a second reservation or raise. A valid new event
  ID after a completed exit starts a genuinely new visit.

### V3-02 — denial replay

- Exact denied retries now replay the original stored response, including its
  original denial `eventId`, reason, detail, flag and authorization identity.
  They do **not** create a second `ENTRY_DENIED` event, flag, authorization,
  command, visit or counter change.
- Covered denials: `PLATE_NOT_REGISTERED`, `STICKER_EXPIRED`,
  `STICKER_REVOKED` and `LANE_BUSY` (HTTP 409). A genuinely new `LANE_BUSY`
  event ID is reevaluated after the lane is free and can approve normally.

### V3-03 — explicit camera identity and provenance

- State-changing `/api/vision/event` requests require a valid explicit
  `eventId` and integer `observedAt`. Per-event provenance is validated:
  live `PLATE_READ` requires `simulated=false`; `CROSSING` requires
  `simulated=true` and remains the only supported execution event.
  Camera heartbeat mutation is delayed until a plate decision's transport
  identity has been resolved.
- `vision_worker.py` freezes pending observations in `_pending_observations`.
  Transport retries resend the original `eventId`, `observedAt`, plate,
  confidence, lane and worker-owned provenance; later frames cannot replace
  the pending identity. Parsed server decisions clear the frozen payload.

### V3-04 — kiosk recovery and honest reporting

- `gate.html` separates confirmed operations (`autoAcked`, `autoCrossed`) from
  in-flight and retrying operations. All mutation responses must pass HTTP and
  `result.ok === true` through `apiDecision()`. Transport failures use bounded
  exponential retries with a stable crossing `requestId`; application-level
  rejections stop automation and display the server's actual message.
- `refresh()` uses `refreshSeq`, `lastCompletedRefresh` and lane validation so
  slow lane/auth polling responses cannot overwrite a newer lane or
  authorization. Authoritative `crossed`/`acknowledged` state can confirm a
  lost response, but never claims parking or slot release unless the crossing
  response actually reported them. Disabled `auto_confirm_parking` /
  `auto_release_bay` settings are not claimed as completed.
- Browser regressions added: transient acknowledgement failure, transient
  crossing failure with stable request identity, stale lane/auth response,
  application-level rejection without movement, and automatic recovery with
  exactly one visit and no duplicate entry/exit movement.

### V3 test evidence

- `tests/test_live_sync.py`: `test_v3_approved_event_replay_before_ack_after_ack_and_after_crossing`,
  `test_v3_original_entry_replay_after_completed_exit_and_new_event`,
  `test_v3_event_mapping_conflicts_and_concurrent_replay`,
  `test_v3_denied_event_retries_return_original_without_new_side_effects`,
  `test_v3_state_changing_events_require_explicit_identity_and_provenance`,
  `test_v3_disabled_simulation_assistance_is_not_claimed`.
- `tests/test_vision_worker.py`:
  `test_transport_retry_preserves_original_observation_identity`.
- Full suite: **98 tests, OK** (42 live-sync/API, 52 vision worker, 4 schema
  migration). Browser smoke: PASS with the V3 recovery scenarios included.
- Explicit replay proof after the final patch: original entrance replay after
  a completed exit returned 200 with the original authorization and `ASSIGNED`
  reason while counts stayed
  `{"visits": 1, "holds": 0, "held_bays": 0, "raises": 2, "auths": 2, "events": 8, "entries": 1, "exits": 1}`;
  gate ended `barrier: closed`, `actionable: null`.
- Final static/integrity checks: all Python modules compile; embedded JavaScript
  parses for `index.html`, `FlowBoard.html`, `StageBoard.html` and `gate.html`;
  `node --check tests/browser_smoke.js` passes; generated and fresh SQLite
  databases return `integrity_check=ok` and `foreign_key_check=[]`;
  `git diff --check` exits 0 with only benign LF→CRLF warnings.
- Visual preservation re-verified: `index.html`, `portal.html` and
  `StageBoard.html` style blocks byte-identical to the backup;
  `FlowBoard.html` differs only by the appended 150-byte `.historical-banner`
  rule; `Basement_Map_Vector.svg` and
  `ParkPulse_V6_Flow_Board_Preview.png` remain byte-identical.

## V4 correction cycle — UAT-01–UAT-08 and Sections 10–15 (2026-11-29)

### Chronological work state

1. Started from the completed V3 working tree on `revision/camera-automated`.
   No V1–V3 record was removed; no commit, stash, reset, merge, push or GitHub
   action was performed. Every change below remains uncommitted.
2. Reproduced and corrected the eight UAT findings in the server, worker and
   UI, then added `tests/test_uat_v4.py` (7 HTTP/SQLite regressions) and 10
   worker CLI/configuration regressions in `tests/test_vision_worker.py`.
3. Applied a second UI refinement pass to `index.html` (Student assignment
   panel, narrow SVG overlay, Admin layout/filtering/draft protection/modal
   focus/metric labels) and `gate.html` (automation-first panel, decision
   strip, workflow, honest worker status, labelled fallback controls).
4. Updated `README_START_HERE.md` with corrected exit commands, camera
   provisioning, availability definitions, V4 notes and troubleshooting;
   updated `QA_SUMMARY.md` with the V4 resolution matrix and final counts;
   this section records the continuation state in `PROGRESS.md`.
5. Re-ran the full Python suite after the last edits and static checks.
   The expanded `tests/browser_smoke.js` V4 E2E suite then passed with exit 0,
   including real worker CLI flows, all Admin tabs at desktop/mobile, the
   Student assignment overlay, Gate automation-first checks, cross-system
   agreement and three-viewport screenshots with zero unexpected console,
   page or network failures.
6. Updated `README_START_HERE.md`, `QA_SUMMARY.md`, `PROGRESS.md` and the new
   `V4_UAT_ACCEPTANCE_REPORT.md` with the verified final counts, screenshot
   evidence, console/network scope, limitations and reproducible commands.

### Files touched in the V4 working tree

- `server.py` — authoritative bay ownership and availability contract,
  camera-key authentication/redaction, registry/settings validation, early
  identity/provenance/receipt handling for non-plate events.
- `vision_worker.py` — effective camera role/lane resolution, startup
  Device/Type/Lane banner, nonzero failure exits and delivered-decision
  semantics for structured denials such as `409 LANE_BUSY`.
- `index.html` — appended `#v4-app-extras` CSS and script-only changes:
  `myVisit()` / `visitState()` / `assignmentPanel()` / narrow `mapMarkup()`
  ring, Admin layout, filter bars, unsaved-draft protection, modal focus and
  authoritative metric labels. Original `<style>` block unchanged.
- `gate.html` — appended `#automation-extras` CSS and script-only changes:
  automation-first layout, decision strip, workflow progression, worker
  status card inferred from server decisions, and manual/synthetic fallback
  labels. Original gate `<style>` block unchanged.
- `tests/test_uat_v4.py` (new, 7 tests) — UAT-01, UAT-02, UAT-04–UAT-08.
  UAT-01 additionally covers `/api/admin/opening` conflicts and
  `/api/admin/resolve-flag` ownership denial; UAT-05 additionally covers a
  reversed sticker issue/expiry range.
- `tests/test_vision_worker.py` (62 tests) — 10 V4 CLI/role/lane/HTTP-delivery
  regressions added to the 52-test worker baseline.
- `tests/browser_smoke.js` — expanded V4 UAT/E2E coverage: viewports,
  screenshots, console/network capture, all Admin tabs, Student assignment,
  Gate automation-first panel, cross-system agreement and real worker CLI
  entrance/exit/lane-mismatch flows. Final run exited 0.
- `README_START_HERE.md`, `QA_SUMMARY.md`, `PROGRESS.md` — V4 documentation.
- Supporting uncommitted source from earlier phases remains required at commit
  time (`db_schema.py`, `demo_data.py`, `seed_demo.py`, `import_legacy.py`,
  `gate.html`, `vision_worker.py`, `ATTRIBUTION.md`,
  `tests/test_schema_migration.py`, `tests/test_uat_v4.py`,
  `tests/test_vision_worker.py`, `requirements-vision.txt`, CI/.gitignore).

### Decisions

- Bay ownership is authoritative: an active `hold`/`active`/`exiting`/`review`
  visit owns its bay. Admin correction/opening, discrepancy reconciliation,
  legacy state, bay observations and expiry recovery may flag or reject an
  attempted release, but cannot silently steal the bay. Admin corrections of
  unowned bays remain functional.
- One availability contract is used everywhere: assignable = `free`, no
  `assigned_visit_id`, no active visit and no open flag. `available` means
  assignable; legacy `occupied` means unavailable. Held/reserved, disputed,
  blocked, unknown and `vehiclesInside` stay distinct additive fields.
- Exit worker commands must be explicit: `--device-id CAM-EXIT --camera-type
  exit --lane exit`. The worker prints the effective Device/Type/Lane and exits
  nonzero on config/transport failures. Structured server denials, including
  `409 LANE_BUSY`, are delivered decisions and are not retried as lost requests.
- Camera keys are generated locally into gitignored `camera_keys.json` (Admin
  create and `provision_key` also generate keys); only SHA-256 hashes are
  stored server-side, and listings redact secrets.
- Registry writes validate real calendar dates, ordered enrollment/sticker
  ranges, `LLLDDDD` plate and `STK-YYYY-NNN` sticker formats, required pairs,
  duplicates and partial updates. Registry rows are distinct from portal
  accounts.
- Settings validate `queue_bands` (three ordered, continuous integer pairs),
  booleans and `pilot_notes` before saving; malformed writes return `4xx` and
  preserve previous settings.
- Non-plate camera events (`BAY_OBSERVATION`, `QUEUE_OBSERVATION`,
  `TURN_AWAY`, `CROSSING`) resolve identity/provenance and exact replays before
  mutation; conflicting reuse returns `409`.
- Student assignment UI shows only that student's server-provided visit, with
  `Reserved` / `Parked` / `Exiting` states and a narrow dashed overlay on the
  unchanged basement SVG. Gate/Admin refinements are app-only additions and
  never claim a browser camera feed, physical sensor or hardware action.
- Branding/colors/fonts, the original SVG and historical preview, basement
  map/bay IDs/zones, FlowBoard 20 screens / 31 arrows, retired Guard artwork
  and schema v5 are preserved.

### Test commands and results

- `python -m unittest discover -s tests -v` → **Ran 115 tests ... OK** (exit 0,
  zero failures/skips). Breakdown: `test_live_sync` 42,
  `test_schema_migration` 4, `test_uat_v4` 7, `test_vision_worker` 62.
- Baseline preserved = 98 tests (42 + 4 + 52 worker); V4 added = 17
  (7 UAT + 10 worker CLI/configuration).
- `python -m unittest tests.test_uat_v4 tests.test_vision_worker -v` →
  **Ran 69 tests ... OK**.
- `python -m py_compile` includes `tests/test_uat_v4.py`; embedded JS parsing,
  `node --check tests/browser_smoke.js` and the historical migration/integrity
  checks remain in the regression set. Final `node tests/browser_smoke.js`
  exited 0 with zero unexpected console/page/HTTP/request failures; exact
  screenshot and console/network evidence is in
  `V4_UAT_ACCEPTANCE_REPORT.md` §§6–7.
- Preservation checks from V1–V3 are not deleted; V4 edits appended narrow
  style/script blocks only and did not overwrite the original style blocks,
  SVG, preview, map, FlowBoard artwork or schema.

### Remaining owner-dependent limitations

- Physical printed-plate webcam recognition is **not verified**. The owner must
  perform the optical check with a printed sheet, correct lighting and webcam
  index 0; deterministic tests do not prove optics or camera hardware.
- No physical barrier, crossing sensor, vehicle detector or bay slot sensor is
  controlled or claimed. Paper-plate mode deliberately runs OCR without YOLO
  vehicle detection; barrier/crossing/parking/release remain labelled
  simulation aids.
- Browser E2E evidence is produced by `tests/browser_smoke.js`; the verified
  V4 screenshot inventory is listed in `V4_UAT_ACCEPTANCE_REPORT.md` §7.
- Gate mutations remain local-demo only; no TLS, central identity provider,
  rate limiting or CSRF production system is claimed.
- Do not commit/push without owner approval. When committing, include every
  required untracked source file listed above; exclude generated DB, keys,
  demo assets, model weights and screenshots.

## V5 targeted UAT corrections (2026-11-29)

V5 continued from the complete, uncommitted V4 tree. No prior work was reset,
stashed, overwritten, merged or committed, and no physical/hardware claim was
added.

### Completed corrections

- **V5-01 — classification:** `server.py` now derives `active_visit_status`
  and `confirmed_park_visit`, and `_classify_bay_rows()` is shared by
  `compute_bay_counts()` and `get_zone_summary()`. Confirmed occupied,
  reserved/held, disputed/unknown, blocked, assignable and vehicles-inside are
  distinct. Legacy `occupied` still means all unavailable. Public summary and
  Admin reports expose the explicit fields; `index.html` labels and CSV rows
  describe recorded unavailable separately; Student zone cards use authoritative
  assignable counts. The UAT-02 assertion that expected a parked visit to remain
  reserved was corrected, and `tests/test_v5_uat.py` proves the exact lifecycle:
  opening `20/0/14/20`, reserved `20/1/13/20`, parked `21/0/13/21`, exit
  `20/0/14/20` (confirmed/reserved/assignable/inside).
- **V5-02 — worker status:** `vision_worker.py` separates transport/delivery
  failure from configuration/auth failure, freezes each synthetic observation,
  bounds retries and prints explicit delivered decisions or actionable redacted
  failures. `-> None` no longer appears. Delivered denials remain successful
  deliveries; connection refused, timeout, malformed responses and exhausted
  retries exit nonzero. Six regressions were added, including four real
  subprocess tests against an unavailable port and a live local server.
- **V5-03 — elapsed time:** `index.html` `age(t)` calls `Date.now()` and
  validates timestamps; malformed/missing values render `not recorded`, future
  values render `just now`. Browser assertions cover min/hr/day outputs and
  assert no `NaN hr ago` or `Invalid Date` appears in rendered pages.
- **V5-04 — Gate authorization:** `gate.html` uses one actionable authorization
  record for plate, verdict, reason, bay, zone, decision strip and workflow.
  A later unrelated denial is shown only in a collapsed observation/history
  section; it cannot inherit or replace an approval's bay/zone/workflow.
- **Gate polish:** primary lane, recognition, decision, bay/zone, barrier,
  authoritative counts and compact workflow are consolidated at the top.
  Worker provenance, history, explanations and detailed internals are secondary
  `<details>` sections. Manual/synthetic fallback remains visible and functional;
  no fake webcam feed was introduced. Browser verifies the primary elements are
  inside the initial `1366×768` viewport.
- **Admin registry polish:** full-width table/nowrap identifiers and plates,
  compact editable rows, internal small-screen scroll and a collapsible
  **Add registry record** form. All creation/edit IDs, validation, drafts,
  filters and saving behavior remain intact.

### Final V5 verification

- Full Python suite: `python -m unittest discover -s tests -v` →
  **Ran 124 tests in 33.621s ... OK** (42 live-sync, 68 worker, 4 schema,
  7 V4 UAT, 3 V5 classification; zero failures/skips).
- Targeted modules: live-sync 42 OK, worker 68 OK, schema 4 OK, V4 UAT 7 OK,
  V5 UAT 3 OK.
- `python -m py_compile` for server, schema, demo data, seeder, importer, worker
  and all tests: exit 0.
- Embedded JavaScript for `index.html`, `FlowBoard.html`, `StageBoard.html`,
  `gate.html` and `node --check tests/browser_smoke.js`: all exit 0.
- `node tests/browser_smoke.js`: exit 0. It includes fresh synthetic worker
  approval/denial, unavailable-server failure, authenticated live camera
  entry→auto-park→exit→slot-release, V3/V4 recovery regressions, V5 count and
  authorization checks, all 12 Admin tabs at three viewports, and console/page/
  network capture with zero unexpected failures.
- Screenshots retained at `1280×850`, `1366×768` and `390×844`; V5 additions
  include `gate-mixed-decisions-1280x850.png` and `gate-1366x768.png`.
- Schema v5 with integrity/foreign-key checks passes; historical byte-identical
  style/SVG/preview checks still pass; `git diff --check` exits 0 (benign
  LF→CRLF warnings only).
- Repository state remains uncommitted: no commit, stash, reset, merge, push or
  backup overwrite.

## V6 — real localhost webcam in the Gate kiosk

### Root cause and fix

- Reproduced freeze cause: capture, `cv2.imshow`/`waitKey`, two CPU EasyOCR
  passes, lazy first EasyOCR model load and blocking HTTP delivery all ran on
  one thread. Windows HighGUI only pumps events inside `waitKey(1)`, so a
  multi-second OCR/model-load stall produced “Not Responding”; 3× upscaling
  defeated smaller ROIs and `frame_stride` only reduced how often the thread
  stalled.
- `vision_worker.py` now keeps camera capture, preview-file writes and status
  updates on the main thread while bounded OCR and delivery worker threads
  consume only the newest frame from a `deque(maxlen=1)`. OCR threads join with
  bounded timeouts; `q`/`Q`, window close, `stop()`, SIGINT and the server's
  stop file all request the same clean shutdown.
- EasyOCR `Reader` is initialized once under a lock, with `cv2.setNumThreads(1)`
  and `torch.set_num_threads(1)` by default (`--ocr-threads`). Confidence,
  normalization, alternatives, multi-frame confirmation, immutable event
  identity, duplicate suppression and bounded retries are unchanged. `observedAt`
  now uses the captured-frame time.
- New optional flags: `--ocr-interval`, `--paper-upscale`, `--paper-ocr-passes`,
  `--preview-fps`, `--ocr-threads`, `--thread-join-timeout`, `--no-ocr-warmup`,
  `--preview-file`, `--status-file`, `--no-preview-file` and `--stop-file`.
  Defaults preserve the V1–V5 recognition behavior.

### Managed lifecycle and browser integration

- `camera_manager.py` owns at most one worker and accepts only validated
  entrance/exit, `webcam:0`–`webcam:9`, bounded paper settings and a trusted
  loopback server URL. No shell, arbitrary argv, camera key or hash reaches the
  browser. Duplicate same-mode start returns `409 CAMERA_ALREADY_RUNNING`; a
  different lane stops the old process fully before starting the new one.
- `server.py` adds loopback-only `/api/gate/camera/devices`, `/status`,
  `/start`, `/stop` and `/preview.mjpg` endpoints. Existing same-origin POST
  protection remains; the MJPEG route validates an ephemeral stream token and
  streams only fresh worker-written JPEG frames. Server shutdown and `atexit`
  clean up the worker.
- `gate.html` gains a compact camera strip with real MJPEG preview, Start/Stop,
  device and lane selects, honest phase/status/readout fields, stale-frame and
  disconnect handling, plus a collapsed diagnostics panel. Camera evidence is
  supplementary only; `/api/gate/state` remains authoritative for plate,
  decision, bay/zone and automatic crossing. Histories, fallback and provenance
  details remain collapsible.
- `START_PARKPULSE.cmd` starts the localhost server from this folder and adds
  `C:\ppvision` to `PYTHONPATH` when present. `.camera/` is gitignored.

### Final V6 verification

- Full Python suite: `python -m unittest discover -s tests -v` →
  **Ran 159 tests in 47.679s ... OK** (42 live-sync, 81 worker, 4 schema,
  7 V4 UAT, 3 V5, 22 camera manager; zero failures/skips).
- `python -m py_compile` for server, schema, demo data, seeder, importer, worker,
  camera manager and all test modules: exit 0.
- Embedded JavaScript extraction plus `node --check` for `index.html`,
  `FlowBoard.html`, `StageBoard.html`, `gate.html` and
  `node --check tests/browser_smoke.js`: all exit 0.
- `node tests/browser_smoke.js`: exit 0 with zero unexpected console/page/network
  failures. New deterministic coverage includes device options, start body,
  real decoded MJPEG frame, phase progression, plate/confidence/result/bay/zone,
  lane switching without stale OCR, disconnect/stale handling, stop, diagnostics
  redaction, XSS-safe camera fields and mobile camera strip.
- Real hardware smoke run through the managed server endpoints: webcam index 0
  started, status reached `processing` with measured `captureFps=29.86`,
  `framesCaptured=176` and `ocrRuns=0`; the MJPEG endpoint returned
  `multipart/x-mixed-replace; boundary=frame` with a real 51,548-byte JPEG.
  Stop returned state `stopped`, removed the stop file, and no camera key/hash
  appeared in status or frame bytes. This proves live capture/preview only; it
  does **not** claim printed-plate recognition.
- Fresh/generated SQLite checks returned `integrity_check=ok` and
  `foreign_key_check=[]` with schema version 5.
- Historical visual checks still pass: original `<style>` blocks in
  `index.html`, `portal.html` and `StageBoard.html` are byte-identical to the
  backup; `FlowBoard.html` differs only by the appended `.historical-banner`
  rule; the SVG and historical preview PNG are byte-identical. Gate additions
  stay inside the existing `#automation-extras` block.
- Screenshots captured at `1280×850`, `1366×768` and `390×844`, including
  `gate-camera-ui-1280x850.png`, `gate-camera-disconnected-1280x850.png` and
  `gate-camera-mobile-390x844.png`; all 19 previous screenshot names remain.
- `git diff --check`: exit 0 (benign LF→CRLF warnings only). Repository remains
  uncommitted: no commit, stash, reset, merge, push or backup overwrite.

## V7 - camera preview/reconnect, CPU OCR, and stream lifecycle (2026-11-29)

### Corrections implemented

- **Preview startup/reconnect (`gate.html`)**: preview is `Connected` only after a real `<img>` frame loads. First-request 503/temporary preview failures keep the same worker session/token, show disconnected/reconnecting state, clear stale preview/failure state as appropriate, and retry with bounded backoff. Worker is not restarted for transient preview fetch failures.
- **Preview usability (`gate.html`)**: desktop preview is a responsive ~4:3 frame (`object-fit: contain`) with a dashed ROI guide rendered from worker-reported `paperRoi`. Gate layout compacted so lane control, plate/verdict/bay/zone, barrier, and camera controls remain visible in the initial 1366x768 viewport.
- **CPU OCR path (`vision_worker.py`)**: OCR consumes newest frame from `_frames` (removed `_claimed` backlog). During OCR/delivery, stale queued frames are dropped before next run. Defaults tuned for real CPU responsiveness: `paper_roi=0.08,0.12,0.92,0.88`, `capture_width=960`, `capture_height=720`, `paper_upscale=1.5`, `paper_ocr_passes=otsu`; ROI/capture settings are configurable/validated. `ocrLatencyMs` remains measured OCR processing latency; `captureFps` remains capture throughput.
- **Stream session lifecycle (`camera_manager.py`, `server.py`)**: manager binds MJPEG streams to generation+token via `begin_stream_session`/`stream_frame`. Stop/start/replacement invalidates old generations; server exits stale/invalid stream sessions so old connections cannot receive new-lane frames. Loopback and token validation remain enforced.
- **Regressions/tests**: added browser 503-then-success same-token reconnect regression and ROI visibility; added/updated camera manager and worker tests for ROI/capture defaults, newest-frame wins, generation-bound stream sessions, and platform-safe PYTHONPATH behavior.

### Verification (completed)

- `python -m py_compile camera_manager.py server.py vision_worker.py tests/test_camera_manager.py tests/test_vision_worker.py` → exit 0.
- `node --check tests/browser_smoke.js` → exit 0.
- `python -m unittest tests.test_camera_manager tests.test_vision_worker.VisionWorkerV6Audit -v` → **37 tests, OK**.
- `python -m unittest discover -s tests -v` → **Ran 161 tests in 44.963s, OK** (0 failures, 0 skips).
- `node tests/browser_smoke.js` → **PASS** (exit 0). Includes V7 503-then-success same-token preview reconnect, ROI visible, 1366x768 first-screen gate visibility, and no unexpected console/page/network failures.
- `git diff --check` → exit 0 (benign LF/CRLF warnings only).
- SQLite: `parkpulse.db` `PRAGMA integrity_check=ok`, `PRAGMA foreign_key_check=[]`.
- Visual preservation against backup `C:\Users\motar\MapuaParkPulse_backups\20261129-150457`: `index.html`, `portal.html`, `StageBoard.html` original style blocks byte-identical; `FlowBoard.html` style differs only by appended `.historical-banner`; `Basement_Map_Vector.svg` and `ParkPulse_V6_Flow_Board_Preview.png` byte-identical.

### Managed real-webcam smoke (completed, no physical plate claim)

Command context: `PYTHONPATH=C:\ppvision`, `CameraWorkerManager` on `webcam:0`, entrance mode, 45.04s run.

- OCR runs completed: **6**
- Capture FPS (reported): **29.64**
- OCR latency (reported average): **1773.01 ms**
- Frames captured: **478**
- States seen: `loading_models`, `opening_camera`, `processing`, `running`
- Preview access responsiveness: **89 checks, 31 fresh frames, avg 0.44ms, max 12.85ms**
- Lifecycle: entrance start/preview/stop and exit start/preview/stop passed; reconnect probe kept worker running after 3s pause and returned a fresh frame.

**Not claimed:** successful physical printed/displayed plate recognition. The owner must present a real plate to the webcam for final optical acceptance.

### Documentation/evidence artifacts

- Updated: `PROGRESS.md`, `QA_SUMMARY.md`, `README_START_HERE.md`.
- Screenshots present from browser smoke runs include `gate-1366x768.png`, `gate-camera-ui-1280x850.png`, `gate-camera-mobile-390x844.png`, `gate-camera-disconnected-1280x850.png` and prior V4/V5/V6 captures.
- Raw managed-camera smoke metrics: `v7_real_camera_metrics.json` (local artifact; do not commit generated/runtime evidence unless owner asks).

