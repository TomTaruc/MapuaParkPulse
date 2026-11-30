# Mapúa ParkPulse - final verification and audit (A-G baseline + V2/V3/V4/V5/V6/V7 corrections)

Branch: `revision/camera-automated`.
Date: 29 November 2026.
Repository state: patched in place; **no commit, stash, push, merge, or GitHub action was performed**.

## A. Executive summary

Software-level acceptance is **PASS** for the A01-A10 correction cycle, the
V2-01-V2-09 corrections, the V3-01-V3-04 corrections, the completed V4 UAT
corrections (UAT-01-UAT-08 plus Sections 10-15), the V5-01-V5-04 corrections,
V6 managed localhost webcam preview/lifecycle, and V7 camera preview/reconnect,
CPU OCR, stream-session lifecycle, and layout/regression fixes. The prototype was
not redesigned: the existing SQLite domain, legacy `/api/state` adapter,
Student/Admin dashboards, basement map, FlowBoard/StageBoard artwork, and
simulated gate kiosk were preserved and hardened in place.

The full Python suite is **161 tests, all passing** (42 live-sync/API, 81
worker, 24 camera manager, 4 schema migration, 7 UAT V4, 3 V5 classification).
Playwright browser smoke also passes, including V7's 503-then-success preview
reconnect regression (same worker token/session, no worker restart), ROI guide
visibility, and 1366x768 first-screen Gate visibility. Managed real-webcam smoke
through `CameraWorkerManager` completed 6 OCR runs over 45.04s with
`captureFps=29.64`, `ocrLatencyMs=1773.01` average (per status sample) and
`framesCaptured=478`; preview frame access checks remained responsive
(`89` checks, `31` fresh frames, avg `0.44ms`, max `12.85ms`).

**Physical webcam validation with a printed paper plate is not claimed here.**
The owner must perform the final optical check with a printed/displayed plate,
correct lighting, and webcam index 0. No physical barrier, crossing sensor, or
real vehicle was exercised; actual (non-simulated) crossing is explicitly
rejected by the server. Paper-plate mode intentionally uses OCR without YOLO
vehicle boxes. All non-hardware software paths covered by deterministic tests
passed.

## B. Scope and method## B. Scope and method

The work followed Stages A–F in order:

1. **Stage A:** read-only reproduction of A01–A09 and confirmation of A10 documentation gaps; baseline compile/tests/JS/visual checks.
2. **Stage B:** vision-worker repair, registry-independent normalization, paper-plate OCR mode, event contract fields, lifecycle cleanup, and 47 mocked tests.
3. **Stage C/D:** schema v4 plus server-authoritative gate state, strict camera-event validation, idempotent lifecycle, provenance labels, safe DOM kiosk, and local-demo hardening.
4. **Stage E:** full regression, static analysis, SQLite integrity, browser smoke, security scan, and visual preservation checks.
5. **Stage F:** isolated seed/bootstrap verification, YOLO weights verification, printable-plate generation, docs/CI/.gitignore/attribution updates, and this report.
6. **V2 groups G1–G5:** read-only reproduction, provenance/simulation split,
   authoritative camera crossing, actionable-approval history, lane ownership,
   expiry recovery, idempotency, worker delivery semantics, worker-owned
   provenance, browser live lifecycle, schema v5 and final regression.
7. **V3-01–V3-04:** read-only reproduction, early transport replay resolution,
   exact denial replay, explicit event identity/provenance, frozen worker
   observations, kiosk in-flight/confirmed state machine, stale-response guards,
   authoritative reporting, bounded recovery and final regression.
8. **V4 UAT:** UAT-01–UAT-08 corrections across bay ownership, the single
   availability contract, camera-key delivery, registry/settings validation,
   non-plate event receipts and the Student assignment UI, followed by the
   Sections 10–15 Gate/Admin/preservation/handoff review and full regression.
 9. **V5 UAT:** V5-01 non-overlapping classification, V5-02 one-shot synthetic
    delivery status, V5-03 elapsed-time formatting and V5-04 actionable Gate
    authorization, plus Gate/Admin layout polish and final full regression.

Evidence classes are deliberately separated: live OCR, replay, still image, synthetic, manual, simulated barrier, simulated crossing, inferred parking, real bay evidence, inferred release, and historical artwork. Recognition provenance and physical-process simulation are independent fields.

## C. Findings and corrections

| ID | Confirmed defect | Correction and evidence |
|---|---|---|
| **A01** | `process_frame_entrance()` only ran OCR inside YOLO vehicle boxes, so a printed plate with zero vehicle detections was never read. | Added `--paper-plate` mode. It runs EasyOCR on validated webcam/still frames with no `vehicle_bboxes()` or YOLO call. Supports `--paper-roi`, `--paper-confirm-frames`, `--min-confidence`, `--preview`, `--max-frames`, clean SIGINT, and capture release. Regression: paper mode uses OCR without vehicle detection; zero-frame live runs fail closed. |
| **A02** | Registry membership biased OCR: `O`→`0` / `I`→`1` rewrites and confidence 1.0 for known plates; confident unregistered plates were suppressed. | `normalize_plate()` no longer consults the registry. It preserves the recognized sequence, validates shape, flags ambiguous characters, and forwards confident unregistered plates to the server. The registry is hint text only. Regression: `ZZZ9999` reaches `send_event()` as a valid live read; ambiguity is flagged, never substituted. |
| **A03** | `/api/gate/state` was descriptive only; camera-created holds could not be driven from an already-open kiosk, and authorization lived in page memory. | Schema v4 adds `gate_authorizations`. Server exposes `authorization`, `canAck`, `canCross`, `stateVersion`, and `authorizationHistory`. `gate.html` polls every 1.5 s and renders server decisions automatically. Browser smoke verifies autosync without typing. |
| **A04** | `/api/gate/cross` returned HTTP 200 with `{ok:false}`, but the client reported success; failed crossings left the button disabled. | Client checks transport status and application `ok`, uses two-step **Acknowledge barrier raise** → **Simulated crossing**, starts the 3 s countdown only after explicit click, cancels on lane change/expiry/error, and re-enables controls honestly. Browser smoke verifies forced ack/cross failures. |
| **A05** | Crossings skipped acknowledged raises; duplicate acks emitted duplicate `GATE_RAISE` events; exit-from-hold was accepted; holds had no timeout sweep. | Legal transitions require matching approved, unexpired, acknowledged authorization with correct lane/direction/visit status. Repeated `eventId`/`requestId`/acks/crosses replay stored results without duplicate visits, bays, counters, or events. Stale commands expire; holds older than `hold_timeout_seconds` are cancelled and bays released. `authorization_ttl_seconds` is admin-controlled (30–3600 s). |
| **A06** | Synthetic observations and inferred parking/release were labelled as camera evidence. | Explicit evidence taxonomy: `live_ocr`, `replay`, `synthetic_plate`, `manual_entry`, `simulated_crossing`, `simulated_barrier`, `inferred_parking`, `bay_camera`, `inferred_release`. Source, sourceMode, simulated flag, and evidence type are separate fields. Tests verify synthetic bay observations are not labelled camera. |
| **A07** | `/api/vision/event` had conditional auth, unknown event types, no device-role/lane checks, and accepted bad confidence/timestamps; malformed numbers caused HTTP 500. | Strict whitelist and auth for every mutating event, including `TURN_AWAY`; `eventId`, `source`, integer `observedAt`, bounded skew, source/mode/simulated consistency, device role/lane checks, replay-of rules, and `hmac.compare_digest` retained. `Content-Type: application/json` is enforced; JSON/origin errors return 4xx, never 500. |
| **A08** | `gate.html` injected server strings via `innerHTML`; `/api/gate/demo-plates` exposed student names publicly; two `index.html` modal fields were unescaped. | Kiosk now uses `createElement`/`textContent` for all server data. Demo plates are local-only and return plate/studentId/sticker/expiry/revoked/enrollment, not full names. `index.html` modal ids and space labels pass through `esc()`. Browser smoke injects `<img src=x onerror=...>` and asserts no element is created. No CSP meta tag was added because the page still contains one inline script; safe DOM construction is used instead. |
| **A09** | Default bind was `0.0.0.0`; gate mutations and demo helper were unauthenticated/unrestricted; `POST /api/state` allowed any signed-in role; health exposed `DB_PATH`. | Default bind is `127.0.0.1`; explicit `--host` remains available. Gate mutations and demo plates are loopback-only. `POST /api/state` requires admin. All `/api/admin/*` endpoints remain admin-only. `/api/health` omits the database path. No camera keys or raw bodies are logged. Secret scan passes. |
| **A10** | Docs lacked exact PowerShell setup, paper-plate commands, printing/positioning/lighting, troubleshooting, evidence table, and consolidated limitations. | `README_START_HERE.md` now gives exact Windows PowerShell commands, `$env:PYTHONPATH='C:\ppvision'`, webcam/replay/still/synthetic commands, print guidance, troubleshooting, clean exit, evidence classification, and explicit no-silent-fallback warning. |

## D. Regression evidence

All commands were run from the repository root. Exact results:

| Check | Result |
|---|---|
| `python -m py_compile server.py db_schema.py demo_data.py seed_demo.py import_legacy.py vision_worker.py camera_manager.py tests/test_live_sync.py tests/test_vision_worker.py tests/test_camera_manager.py tests/test_schema_migration.py tests/test_uat_v4.py tests/test_v5_uat.py` | Exit 0 |
| `python -m unittest discover -s tests -v` (final V7) | **Ran 161 tests in 44.963s - OK** (0 failures, 0 skips). |
| Targeted V7 camera/worker regressions | `python -m unittest tests.test_camera_manager tests.test_vision_worker.VisionWorkerV6Audit -v` - **37 tests, OK**. |
| Playwright browser smoke | `node tests/browser_smoke.js` - Exit 0, PASS. Includes V7 503-then-success preview on same token/session with no worker restart, ROI guide visible, lane/device camera controls, disconnect/stop handling, and 1366x768 first-screen visibility. |
| Embedded JS parse for `index.html`, `FlowBoard.html`, `StageBoard.html`, `gate.html` | PASS |
| `node --check tests/browser_smoke.js` | Exit 0 |
| `git diff --check` | Exit 0 (benign LF/CRLF warnings only) |
| SQLite integrity/FK | `parkpulse.db`: `integrity_check=ok`, `foreign_key_check=[]` |
| Managed real webcam smoke (V7) | `CameraWorkerManager` on `webcam:0`, entrance: 45.04s, **6 OCR runs**, **captureFps 29.64**, **ocrLatencyMs 1773.01**, **478 frames captured**. Preview access checks: 89 total, 31 fresh, avg 0.44ms, max 12.85ms. No physical printed-plate recognition claimed. |
| Managed lifecycle smoke (V7) | Entrance start/preview/stop and exit start/preview/stop passed; reconnect probe kept worker running after pause and returned fresh frame. |
| Visual preservation vs backup `20261129-150457` | `index.html`, `portal.html`, `StageBoard.html` original style blocks byte-identical; `FlowBoard.html` style differs only by appended `.historical-banner`; `Basement_Map_Vector.svg` and `ParkPulse_V6_Flow_Board_Preview.png` byte-identical. |
| YAML parse of `.github/workflows/sync-audit.yml` | PASS |
| Tracked-source private-key/token scan | PASS — no matches |
| Fresh v5 + v3→v5 + v4→v5 SQLite migration | Version 5, `integrity_check=ok`, `foreign_key_check=[]` |
| Read-only check of generated `parkpulse.db` | Existing file is v3, `integrity_check=ok`, `foreign_key_check=[]`; startup forward-migrates it, and no forced write was performed by the audit |
| Isolated copied-project startup with private DB/port | PASS — `/api/health` ok, `/gate` HTTP 200 |
| Isolated `seed_demo.py` run | 10 students, 10 vehicles, 4 cameras, print sheet and `ZZZ9999.svg` generated |
| `demo_assets/models/yolov8n.pt` load | Loaded by Ultralytics; 80 classes; 6,549,796 bytes; SHA-256 `F59B3D833E2FF32E194B5BB8E08D211DC7C5BDF144B90D2C8412C47CCFC83B36` |

Browser smoke final assertion (V4 final run, exit 0):

> PASS browser: Home/Gate navigation, 20 nodes/31 arrows, Guard retired, manual entry/exit, V1–V3 recovery/rejection/fallback/XSS, Student assignment plate/bay/zone/state/times/SVG ring with automatic clearing, Gate automation-first evidence/decision/barrier/workflow panel with no fake camera feed, all 12 Admin sections at desktop/mobile with unsaved-draft and modal focus checks, camera-key heartbeat auth/redaction, malformed settings validation, real `vision_worker.py` entrance/exit and lane-mismatch rejection, cross-system count/visit/bay agreement across Student/Admin/Gate/public summary/reports/CSV/legacy state, screenshot viewports 1280x850/1366x768/390x844, zero unexpected console/page/network failures.

V5 final browser assertion (exit 0) additionally confirms valid elapsed-time
formatting with no `NaN hr ago`/`Invalid Date`, non-overlapping
confirmed/reserved/unavailable counts in Gate/reports/CSV, a later unrelated
denial kept out of the actionable approval's plate/bay/zone/workflow, an
undelivered synthetic worker exiting nonzero without `-> None`, and a readable
full-width Admin registry with a collapsible add form.

Exact screenshot filenames, viewport grouping and console/network scope are in
`V4_UAT_ACCEPTANCE_REPORT.md` §§6–7. V5 adds
`gate-mixed-decisions-1280x850.png` and `gate-1366x768.png` to the retained
evidence set. The preserved audit screenshots are
`homepage-audit.png`, `flowboard-audit.png`, `gate-audit.png` and
`gate-live-audit.png`.

Dependency checks on this machine: cv2 5.1.0, numpy 2.4.6, torch 2.15.0+cpu, torchvision 0.29.2+cpu, ultralytics 8.4.220, easyocr 1.7.2. Webcam index 0 opens at 640×480; indexes 1–3 fail.

## E. Preserved behavior and visual identity

- Opening inventory remains **20 occupied / 14 available**; a simulated entry shows 21/13 in Student and Admin; exit returns to 20/14.
- Student and Admin portals, reports, analytics, notices, discrepancies, settings, basement map, bay IDs, and zones remain intact.
- Guard remains retired as account, login role, operational interface, mutation endpoint, live route, and workflow dependency. FlowBoard/StageBoard Guard screens are labelled historical artwork only.
- `index.html`, `portal.html`, and `StageBoard.html` `<style>` blocks are byte-identical to the pre-modification backup.
- `FlowBoard.html` `<style>` differs only by the appended `.historical-banner` rule.
- `Basement_Map_Vector.svg` and `ParkPulse_V6_Flow_Board_Preview.png` are byte-identical to the backup.
- V4 preserved those checks: the second UI refinement pass only appended
  `index.html` (`#v4-app-extras`) and `gate.html` (`#automation-extras`) style
  blocks plus script changes; branding, colors, fonts, the original SVG,
  historical preview, basement map/bay IDs/zones, 20 FlowBoard screens with
  31 arrows, retired Guard artwork and schema v5 remain intact. No preservation
  file was overwritten by the V4 documentation pass.

## F. Limitations and owner acceptance

- **Not verified:** physical printed-plate recognition from the actual webcam. The software path is implemented and mocked-tested; the owner must perform the optical demo.
- The barrier, crossing, parking confirmation, and release are **simulated** and explicitly labelled. No physical gate hardware, vehicle detector, crossing sensor, or bay slot sensor is controlled. Camera `CROSSING` events with `simulated=false` are rejected with `"Only simulated crossing is supported by this prototype"`.
- V4 paper-plate mode reads printed text with OCR and deliberately does **not** call YOLO vehicle detection; passing worker tests do not validate printed-plate optics, a real camera, or hardware actuation.
- Live OCR and simulated processes are independent: a live plate read may authorize a simulated crossing, but that does not turn the crossing, barrier, parking, or release into physical observations.
- Student/Admin updates use polling (~650 ms; gate ~1.5 s), not push. Backgrounded tabs can lag.
- Gate mutations are local-demo only; this is not a production access-control system. There is no TLS, central identity provider, rate limiting, or CSRF token. Same-origin checks are enforced when `Origin`/`Referer` is present, and all server data in the kiosk is rendered with safe DOM nodes.
- Published Replit deployments may use ephemeral storage; persistence across redeployments or multiple instances is not claimed.
- Generated database, camera keys, demo assets, model weights, venvs, and QA screenshots are gitignored and must be regenerated locally.
- Review `ATTRIBUTION.md` before redistribution: Ultralytics YOLOv8 is AGPL-3.0.

## G. Handoff and final sign-off

Acceptance: **software-level PASS for A01–A10, V2-01–V2-09, V3-01–V3-04, V4 UAT-01–UAT-08 / Sections 10–15 and V5-01–V5-04; physical webcam validation owner-dependent**.

Owner demo commands are in `README_START_HERE.md`. Minimum sequence:

```powershell
python seed_demo.py
python server.py --host 127.0.0.1 --port 3000
$env:PYTHONPATH = 'C:\ppvision'
python vision_worker.py --source webcam:0 --paper-plate --device-id CAM-ENTRANCE --server http://127.0.0.1:3000 --paper-confirm-frames 2 --min-confidence 0.6
```

For the exit lane (after an active visit exists), switch `/gate` to Exit and use
the explicit role/lane flags in every synthetic or webcam exit command:

```powershell
python vision_worker.py --source webcam:0 --paper-plate --device-id CAM-EXIT --camera-type exit --lane exit --server http://127.0.0.1:3000 --paper-confirm-frames 2 --min-confidence 0.6
```

Open `/gate` before starting the worker. Print `ABC1234` for approval and `ZZZ9999` for a confident OCR read followed by a server denial. Student login: `202600001` / `DemoStudent#26`. Admin login: `admin.demo` / `DemoAdmin#26`. New camera keys are generated into gitignored `camera_keys.json`; only hashes are stored server-side.

Before committing, include every required untracked source file listed in `PROGRESS.md`; CI references them. Do not commit generated runtime data, camera keys, model weights, or screenshots.

## H. V2-01–V2-09 resolution matrix

| ID | Root cause | Files / functions corrected | Tests and observed result | Limitation |
|---|---|---|---|---|
| **V2-01** | Plate-decision `simulated` was conflated with permission to simulate the physical process. A live OCR approval therefore could not complete the simulated barrier/crossing lifecycle. | `server.py`: `attempt_entry()`, `confirm_entry_crossing()`, `confirm_parking()`, `confirm_exit_crossing()`, `_command_view()`, `record_authorization()`, `_authorization_view()`, `cross_with_authorization()`, `build_gate_state()`. `gate.html`: live provenance labels. | `test_live_camera_authorization_crosses_simulated_lifecycle`; browser authenticated live entry→cross→auto-park→exit→release. **PASS**. | OCR is live only when a real worker supplies it; no printed-plate optical validation is claimed. |
| **V2-02** | The already-open kiosk excluded live-source decisions, so a camera authorization was not actionable without a second manual authorization. | `gate.html`: `autoAdvanceLive()`, `autoAcked`, `autoCrossed`, live-source exclusions removed, reset/lane clears, polling-race status preservation. | Browser smoke uses `/api/vision/event` with `sourceMode=live`, `source=webcam`, `simulated=false`; no `#authorizeBtn` compensation. **PASS**. | Kiosk polling is ~1.5 s; backgrounded tabs may lag. |
| **V2-03** | Camera `CROSSING` had no authoritative authorization binding; actual crossing was unsupported but not explicitly rejected. | `server.py`: `/api/vision/event` `CROSSING`, `cross_with_authorization()`. | Camera lifecycle test uses `authorizationId` and `simulated=true`; validation tests reject contradictions. Non-simulated crossing is rejected. **PASS**. | No physical crossing sensor or gate hardware is supported by the prototype. |
| **V2-04** | A later denial could hide a still-actionable earlier approval; crossed/expired decisions were mixed with current state. | `server.py`: `build_gate_state()` (`actionableAuthorization`, `lastPlateDecision`, `authorizationHistory`). | `test_later_denial_does_not_hide_actionable_approval`. **PASS**. | History is retained for audit only; a crossed authorization cannot be reused. |
| **V2-05** | Simultaneous requests could create two lane owners, two active raises, or duplicate reservations. | `server.py`: `_active_authorization()`, `_stored_authorization_response()`, 409 `LANE_BUSY` mapping; `db_schema.py`: v5 lane indexes. | `test_concurrent_authorizations_leave_one_lane_owner` uses two threads: one 200, one 409; one hold and one active raise. **PASS**. | Busy-lane observations are rejected for retry, not queued; no fairness queue is claimed. |
| **V2-06** | Expiry could leave a stale raise/open barrier and held bay; recovery was not deterministic or idempotent. | `server.py`: `_expire_gate_state()`, `build_gate_state()` barrier derivation, recovery lower command. | `test_expired_authorization_recovers_lane_idempotently` verifies closed barrier, cancelled visit, free bay, expired raise, one recovery lower, one `GATE_RECOVERY`, unrelated exit still pending. **PASS**. | Recovery is simulation-state recovery, not physical barrier actuation. |
| **V2-07** | Transport idempotency and domain repeats were conflated; a new event ID could lose identity or restart a reservation. | `server.py`: `record_authorization()`, `gate_authorization_events`; `db_schema.py`: v5 table and request key mapping. | `test_new_event_id_repeats_decision_without_new_reservation`, `test_conflicting_request_reuse_and_provenance_are_rejected`, duplicate event/request tests. One hold, one active raise, two event identities, conflicting reuse 409. **PASS**. | Only new-event repeats of an active authorization replay without a new reservation; conflicting domain repeats are rejected. |
| **V2-08** | Worker treated structured server decisions (`HTTPError` 409) as delivery failure and retried/quarantined them; retry bounds were not explicit. | `vision_worker.py`: `_send_succeeded()`, `_delivery_response_from_error()`, `_delivery_attempts()`, `_retry_after()`, `max_delivery_attempts`, `delivery_retry_delay_s`, optional-import substitutes. | `test_domain_denial_is_delivered_and_commits_duplicate_cooldown`, `test_camera_auth_failure_is_not_treated_as_delivered`, `test_transport_failures_retry_with_bounded_event_identity`. **PASS**. | Retries are bounded per observation; no durable outbox is claimed across process restarts. |
| **V2-09** | Caller-supplied provenance could contradict the actual worker source; a duplicate `recognition_source` argument could break command issuance. | `vision_worker.py`: `send_event()` owns `source`, `sourceMode`, `simulated`, `deviceId`, `observedAt`; `server.py`: `_issue_gate_command()` argument fix and provenance validation. | `test_send_event_overwrites_contradictory_provenance`, `test_conflicting_request_reuse_and_provenance_are_rejected`. Caller `eventId` preserved; contradictory claims overwritten. **PASS**. | Server still validates every camera event; browser clients never receive camera credentials. |

### H.1 Counts and disposition

| Suite / check | Count | Pass | Fail | Skip | Unexecuted |
|---|---:|---:|---:|---:|---:|
| `python -m unittest discover -s tests -v` (V4 final) | 115 | 115 | 0 | 0 | 0 |
| — `tests.test_live_sync` | 42 | 42 | 0 | 0 | 0 |
| — `tests.test_vision_worker` (V3 baseline 52 + V4 10) | 62 | 62 | 0 | 0 | 0 |
| — `tests.test_schema_migration` | 4 | 4 | 0 | 0 | 0 |
| — `tests.test_uat_v4` | 7 | 7 | 0 | 0 | 0 |
| `node tests/browser_smoke.js` | 1 browser scenario suite | PASS (V4 final, exit 0) | 0 | 0 | 0 |
| Physical printed-plate webcam demo | Not automated | — | — | — | 1 owner-dependent manual demonstration |

The worker suite is deterministic and passes without installed `cv2`, OCR, or
torch packages by using local substitutes; it does not verify optical OCR or
camera hardware. Local dependency/model verification and exact PowerShell demo
commands are in `README_START_HERE.md`.

## I. V3-01–V3-04 resolution matrix

| ID | Confirmed defect | Correction and evidence | Result |
|---|---|---|---|
| **V3-01** | Transport replay was resolved inside the domain layer, so a duplicate approved event after a completed exit could replay a stale approval, and conflicting reuse could expose or mutate another identity. | `server.py`: `_prior_authorization_decision()`, `_replayed_authorization_response()`; early checks in `/api/vision/event` and `/api/gate/authorize`; `gate_authorization_events` mapping; controlled 409 conflicts. Tests: `test_v3_approved_event_replay_before_ack_after_ack_and_after_crossing`, `test_v3_original_entry_replay_after_completed_exit_and_new_event`, `test_v3_event_mapping_conflicts_and_concurrent_replay`. | **PASS** — duplicate approved events before ack, after ack and after crossing, original entrance replay after completed exit, duplicate exit replay, mapped-event replay, plate/device/lane/source conflicts, 8 concurrent identical submissions and a valid new event after exit all preserve the expected DB state and side effects. |
| **V3-02** | An exact denied retry created another `ENTRY_DENIED` event/flag/authorization instead of returning the original denial. | Stored denial responses are replayed before domain mutation, preserving the original denial `eventId`, reason, detail, flag and authorization identity; a new event ID reevaluates `LANE_BUSY`. Test: `test_v3_denied_event_retries_return_original_without_new_side_effects`. | **PASS** — unregistered, expired, revoked and `LANE_BUSY` retries produce no new event, flag, authorization, command, visit or counter; a genuinely new `LANE_BUSY` event approves after the lane is free. |
| **V3-03** | State-changing camera requests could omit identity/provenance; contradictory live/simulated labels were accepted; worker retries could replace an observation's identity with a later frame. | `server.py` requires explicit `eventId` and integer `observedAt` for all non-heartbeat events and validates event-specific `simulated` (live `PLATE_READ=false`, `CROSSING=true`); heartbeat mutation is delayed until identity resolution. `vision_worker.py` freezes pending observations. Tests: `test_v3_state_changing_events_require_explicit_identity_and_provenance`, `test_transport_retry_preserves_original_observation_identity`. | **PASS** — missing/invalid identity and contradictory provenance return 400 with zero writes; three transport retries send byte-identical payloads with the original plate, time, lane and worker-owned provenance. |
| **V3-04** | The kiosk treated in-flight mutations as success, trusted HTTP 200 without `ok`, could overwrite state with stale lane/auth polling responses, and could claim parking/release that the crossing response did not report. | `gate.html`: `apiDecision()`, in-flight/confirmed sets, bounded backoff with stable `requestId`, `refreshSeq`/`lastCompletedRefresh`/lane guards, authoritative `crossed` confirmation and honest parking/release suffixes. Browser regressions: transient ack failure, transient crossing failure, stale lane/auth response, application-level rejection, automatic recovery. | **PASS** — ack/cross each retry once, crossing retry keeps the same request ID, stale `STALE-AUTH` cannot overwrite the exit lane, an `ok:false` ack performs zero crossings, and every recovered plate has exactly one visit with no duplicate entry/exit movement. |

Explicit replay proof after the final patch: original `entry-retry` replay after
a completed entry and exit returned HTTP 200 with the original authorization ID
and `ASSIGNED` reason, while counts stayed
`{"visits": 1, "holds": 0, "held_bays": 0, "raises": 2, "auths": 2, "events": 8, "entries": 1, "exits": 1}`
and the entrance gate ended `barrier: closed`, `actionable: null`. The full live
lifecycle proof is the authenticated browser scenario: live OCR entry → simulated
crossing → auto-park → Student/Admin sync → authorized exit → simulated crossing
→ slot release, with no manual plate reauthorization.

## J. V4 UAT resolution matrix (2026-11-29)

Branch `revision/camera-automated`; all V4 source and document changes are
**uncommitted** in the working tree. No commit, stash, reset, merge or push was
performed. Section numbers 10–15 below describe the current reviewer-visible
Gate/Admin/preservation/handoff items; their exact titles were not supplied, so
each note states what was actually verified in the files.

| ID | Verified issue | Correction / evidence file and test | Status | Notes |
|---|---|---|---|---|
| **UAT-01** | An active bay could be released or reassigned by corrections, opening verification, discrepancy resolution, observations or legacy state. | `server.py` `active_visit_for_bay()` / `_expected_bay_status_for_visit()` guards in entry/reservation, confirm-parking/exit, hold cancellation, `/api/admin/correction`, `/api/admin/opening`, `/api/admin/resolve-flag`, legacy `/api/state`, `BAY_OBSERVATION` and expiry recovery. `tests/test_uat_v4.py::test_uat01_ownership_survives_corrections_and_observations`. | **PASS** | Correction attempts create `MANUAL_RELEASE_ACTIVE_VISIT` / `BAY_STATE_CONFLICT` discrepancies; opening reports the bay in `conflicts`; resolve-flag returns `409`. Corrections of unowned bays still work; two active visits keep distinct bays and both exit cleanly. |
| **UAT-02** | Public, Student, zone, Gate, Admin and report counts did not share one availability definition. | `server.py` `_bay_availability_rows()`, `_bay_is_assignable()`, `compute_bay_counts()`, `get_zone_summary()`, `build_public_summary()`, `build_legacy_state()`; `index.html`, `gate.html`; `tests/test_uat_v4.py::test_uat02_single_availability_contract_across_consumers`. | **PASS** | `available` = assignable (`free`, unassigned, no active visit, no open flag); legacy `occupied` = all unavailable. Held/reserved/disputed/blocked/unknown and `vehiclesInside` remain separate. Exhausting assignable bays denies with `NO_BAYS_AVAILABLE` / `NO_ELIGIBLE_BAY` and reserves nothing. |
| **UAT-03** | README exit commands omitted `--camera-type exit --lane exit`, so the documented command did not match the explicit exit configuration. | `README_START_HERE.md` (every synthetic/webcam exit command, camera provisioning, startup banner and failure semantics); `vision_worker.py` `_resolve_camera_role()` / `_resolve_camera_lane()` / `main()`; `tests/test_vision_worker.py` (role inference, conflicting device/role, lane conflict, HTTP 400/401 and structured 409 tests). | **PASS** | Worker prints effective **Device / Type / Lane** and exits nonzero on config/transport failures. Structured `409 LANE_BUSY` is a delivered decision, not a transport failure; keys are provisioned into gitignored `camera_keys.json`, with only hashes stored server-side. |
| **UAT-04** | Operational camera events were not uniformly authenticated or safely listed. | `server.py` `authenticate_camera()` / camera listings with `[redacted]`; `demo_data.py` `issue_camera_key()`; `tests/test_uat_v4.py::test_uat04_camera_events_require_secure_key_and_never_leak_it`. | **PASS** | Keyless and wrong-key events return `401`; valid key accepted; create response and Admin listing expose no plaintext, hash or config secret; duplicate camera ID `409`; wrong device role rejected `400`. Admin create/`provision_key` generate keys locally; only SHA-256 hashes are stored. |
| **UAT-05** | Registry writes accepted invalid dates, format/pair mismatches and duplicates; partial updates could corrupt dates. | `server.py` `_iso_date_string()`, `_date_order()`, `_valid_plate()`, `_valid_sticker()`, `/api/admin/students`; `tests/test_uat_v4.py::test_uat05_registry_dates_vehicles_and_account_separation`. | **PASS** | Rejects non-calendar dates, reversed enrollment ranges and reversed sticker issue/expiry ranges, plate-only or sticker-only pairs, bad formats, duplicate plate/sticker and bad partial updates. Registry rows are distinct from portal accounts (`account_linked=false`). |
| **UAT-06** | Malformed settings could be saved or produce a `QUEUE_OBSERVATION` 500. | `server.py` `_parse_queue_bands()`, `_strict_bool()`, pilot-note validation in `/api/admin/settings`; `tests/test_uat_v4.py::test_uat06_settings_validation_is_controlled_and_non_destructive`. | **PASS** | Bad `queue_bands`, boolean and `pilot_notes` writes return `400`, previous settings are byte-equal after reload, and a queue observation still succeeds. Supported boolean spellings normalize to lowercase `true`/`false`. |
| **UAT-07** | Non-plate camera events lacked early identity/provenance/idempotency, so replays could add flags, samples, visits or movements. | `server.py` `RECEIPT_EVENT_TYPES` early resolution in `/api/vision/event`; `tests/test_uat_v4.py::test_uat07_non_plate_event_replays_and_conflicts`. | **PASS** | `BAY_OBSERVATION`, `QUEUE_OBSERVATION`, `TURN_AWAY` and `CROSSING` require identity before mutation. Exact replays return stored decisions with `transportReplay` and add no flag, queue sample, visit or counter change; conflicting identity reuse returns `409`. |
| **UAT-08** | Student dashboard gave no compact, authoritative view of the current parking assignment. | `index.html` `assignmentPanel()`, `visitState()`, `mapMarkup()` narrow `#v4-app-extras` dashed ring; `tests/test_uat_v4.py::test_uat08_student_assignment_payload_and_automatic_clearing`. | **PASS** | Server-provided `myVisit` renders `Reserved` / `Parked` / `Exiting`, bay, zone, plate and timestamps; the SVG overlay is a narrow dashed ring over the original map. Panel clears and bay becomes available after exit. |
| **Section 10** | Gate needed an automation-first layout with an honest worker panel and clearly labelled fallback. | `gate.html` `#automation-extras`, automation panel, decision strip, five-step workflow, worker status card and fallback labels; `tests/browser_smoke.js`. | **PASS (software)** | No browser camera feed, synthetic feed or hardware claim; worker status is inferred from server decision history. Verified in `gate-awaiting-1280x850.png`, `gate-approved-1280x850.png`, `gate-denied-1280x850.png`, `gate-mobile-390x844.png`, `gate-audit.png` and `gate-live-audit.png`. |
| **Section 11** | Admin layout/usability, unsaved-input protection, modal focus and authoritative metric labels. | `index.html` `#v4-app-extras`, filter bars/table scroll, draft preservation with `beforeunload`, `openModal()` focus and Tab trap, `RECORDED UNAVAILABLE` / `AVAILABLE TO ASSIGN` labels. | **PASS (software)** | Metrics describe server counts; second UI pass left the original `<style>` block untouched. All 12 Admin tabs were exercised at desktop and mobile; evidence in `admin-overview-1280x850.png`, `admin-registry-1280x850.png`, `admin-discrepancies-1280x850.png`, `admin-overview-1366x768.png` and `admin-overview-390x844.png`. |
| **Section 12** | Branding, colors, fonts, original SVG and historical preview had to survive V4. | Historical byte-identical checks in Section E; current `index.html` and `gate.html` use appended `#v4-app-extras` / `#automation-extras` blocks. | **PASS** | No branding, palette, font, SVG or preview replacement; V4 added narrow app-only CSS and script changes only. |
| **Section 13** | Basement map/bay IDs/zones, FlowBoard 20 screens / 31 arrows, retired Guard and schema v5 had to remain intact. | `server.py`, `db_schema.py`, `index.html`, `FlowBoard.html`, `StageBoard.html`, `portal.html`; historical preservation checks in Section E. | **PASS** | Map IDs/zones unchanged; Guard remains retired with historical artwork only; schema version remains 5. |
| **Section 14** | Availability terminology had to agree across public summary, dashboards, Gate, inventory, reports/exports and authorization. | `server.py` availability functions and `build_public_summary()` / `build_legacy_state()` / Admin dashboard; `index.html`, `gate.html`; `tests/test_uat_v4.py::test_uat02_single_availability_contract_across_consumers`. | **PASS** | One contract is authoritative; no consumer treats held/disputed/blocked/unknown or vehicles-inside as freely assignable. |
| **Section 15** | Handoff had to be honest and reproducible without physical or hardware claims. | `README_START_HERE.md`, `PROGRESS.md`, `QA_SUMMARY.md`, `V4_UAT_ACCEPTANCE_REPORT.md`; full Python suite, browser E2E and owner-dependent checks below. | **PASS (software) / owner-dependent** | Branch remains uncommitted. Physical printed-plate webcam validation, real barrier/crossing hardware, vehicle detection and bay slot sensors are explicitly **not claimed**; browser E2E final run exited 0 with zero unexpected console/page/network failures. |

### J.1 V4 test totals and preservation checks

- Final full suite: `python -m unittest discover -s tests -v` → **Ran 115 tests ... OK** (exit 0, zero failures/skips).
- Breakdown: `tests.test_live_sync` 42, `tests.test_schema_migration` 4,
  `tests.test_uat_v4` 7, `tests.test_vision_worker` 62. Baseline preserved =
  98 (42 + 4 + 52 worker); V4 added = 17 (7 UAT + 10 worker CLI/configuration).
- V4 targeted: `python -m unittest tests.test_uat_v4 tests.test_vision_worker -v` → **Ran 69 tests ... OK**.
- `python -m py_compile` including `tests/test_uat_v4.py`, embedded JS parsing and
  `node --check tests/browser_smoke.js` are part of the regression command set.
  The final `node tests/browser_smoke.js` run exited 0; console/page/HTTP/request
  failures were captured per page and asserted empty except three path-specific
  injected failures (500 ack, 500 cross, 409 cross). Exact screenshot evidence is
  in `V4_UAT_ACCEPTANCE_REPORT.md` §7.
- Preservation: historical byte-identical checks for the original style blocks,
  `Basement_Map_Vector.svg` and `ParkPulse_V6_Flow_Board_Preview.png` remain
  recorded in Section E; V4 edits appended narrow style/script additions only.

## K. V5-01–V5-04 resolution matrix (2026-11-29)

Branch `revision/camera-automated`. All V5 source, test and documentation changes
remain **uncommitted**; no commit, stash, reset, merge, push, backup overwrite or
GitHub action was performed.

| ID | Confirmed defect | Correction and evidence | Result |
|---|---|---|---|
| **V5-01** | `compute_bay_counts()` and `get_zone_summary()` counted a confirmed parked visit as both occupied and reserved/held, and legacy `occupied` could be read as confirmed occupancy. | `server.py` `_bay_availability_rows()` adds `active_visit_status` / `confirmed_park_visit`; shared `_classify_bay_rows()` separates confirmed occupied, reserved/held, disputed and assignable; legacy `occupied` remains `unavailable`. `build_public_summary()` and `/api/admin/reports` expose explicit fields; `index.html` and `gate.html` use authoritative labels; `tests/test_uat_v4.py` UAT-02 assertion corrected and `tests/test_v5_uat.py` added. | **PASS** — opening `20/0/14/20`, reserved `20/1/13/20`, parked `21/0/13/21`, exit `20/0/14/20` for confirmed/reserved/assignable/inside. Auto-confirm disabled keeps the bay reserved; an unresolved post-exit discrepancy stays unavailable without becoming reserved or confirmed. |
| **V5-02** | One-shot synthetic worker printed `Synthetic plate ... -> None` and exited `0` even when connection was refused or retries were exhausted. | `vision_worker.py` separates `delivery_error` from `configuration_error`, freezes payload identity, bounds retries, detects malformed responses and reports delivered decisions explicitly. `tests/test_vision_worker.py` adds two bounded/malformed regressions plus four real subprocess tests (unavailable port, denied plate, approved plate, lane mismatch). | **PASS** — transport failure/malformed response/config conflict exits `2` with a redacted actionable message; delivered approval and delivered `PLATE_NOT_REGISTERED` denial exit `0`; no `-> None`, no credential leakage, immutable `eventId`/`observedAt`. |
| **V5-03** | `age(t)` used `Date.now` without invoking it, producing `NaN hr ago`, and bad timestamps could reach date formatting. | `index.html` `age(t)` now calls `Date.now()`, validates with `hasTime` and `Number.isFinite`, and returns `not recorded` for missing/malformed values, `just now` for future/recent values, then min/hr/day strings. | **PASS** — browser asserts `invalid`/`missing` → `not recorded`, future → `just now`, 2 min → `2 min ago`, 3 hr → `3 hr ago`, 2 days → `2 days ago`; no page text contains `NaN hr ago` or `Invalid Date`. |
| **V5-04** | The Gate kiosk mixed the latest denied plate into an approved vehicle's plate, reason, assigned bay/zone and workflow. | `gate.html` `gateRecords()`/`isActionableAuthorization()` drive one consistent actionable record for `#autoPlate`, `#autoDecision`, `#autoReason`, `#autoBay`, `#autoZone`, decision strip and workflow. Unrelated observations move to collapsed `#latestObservation*` fields; worker provenance and history are secondary `<details>`. | **PASS** — mocked approved `ABC1234` with later denied `ZZZ9999` keeps `ABC1234 / APPROVED / S-11` in all primary fields, shows `ZZZ9999 / DENIED / UNREGISTERED_PLATE` separately, and keeps the approved workflow active rather than blocked. |

### K.1 Layout and preservation polish

- Gate: the primary lane control, actionable plate/verdict/bay/zone, barrier,
  assignable/confirmed-occupied/reserved/inside counts and compact workflow are
  consolidated near the top. Provenance, worker internals, history and detailed
  explanations are collapsed; manual/synthetic fallback remains visible and
  functional. The browser asserts `#autoPlate`, `#autoDecision`, `#autoBay` and
  `#barrier` are inside the first `1366×768` viewport, with screenshots at
  `1280×850`, `1366×768` and `390×844`. V5 added no fake webcam feed; V6 adds
   a real localhost worker stream in §L.
- Admin: the registry is a full-width table with nowrap IDs/plates, compact
  editable rows, internal horizontal scrolling on small screens and a
  collapsible **Add registry record** form. Validation, filters, draft
  protection and editing IDs are unchanged.
- Student assignment, original basement map, Admin overview/sidebar, protected
  SVG/FlowBoard artwork, typography, colors and schema v5 remain intact. Guard
  remains retired. `index.html`, `portal.html` and `StageBoard.html` original
  `<style>` blocks are still byte-identical to the backup; `FlowBoard.html`
  differs only by the appended `.historical-banner` rule; the SVG and historical
  PNG remain byte-identical.

### K.2 Current totals and final evidence

| Suite / check | Count | Pass | Fail | Skip | Unexecuted |
|---|---:|---:|---:|---:|---:|
| `python -m unittest discover -s tests -v` (V5 final) | 124 | 124 | 0 | 0 | 0 |
| — `tests.test_live_sync` | 42 | 42 | 0 | 0 | 0 |
| — `tests.test_vision_worker` (V3 52 + V4 10 + V5 6) | 68 | 68 | 0 | 0 | 0 |
| — `tests.test_schema_migration` | 4 | 4 | 0 | 0 | 0 |
| — `tests.test_uat_v4` | 7 | 7 | 0 | 0 | 0 |
| — `tests.test_v5_uat` | 3 | 3 | 0 | 0 | 0 |
| `node tests/browser_smoke.js` | 1 scenario suite | PASS, exit 0 | 0 | 0 | 0 |
| Physical printed-plate webcam demo | Not automated | — | — | — | 1 owner-dependent manual demonstration |

- `python -m py_compile` for all tracked Python modules and tests: exit 0.
- Embedded JavaScript extraction plus `node --check` for `index.html`,
  `FlowBoard.html`, `StageBoard.html`, `gate.html` and
  `tests/browser_smoke.js`: all exit 0.
- Fresh schema v5 / v3→v5 / v4→v5 migration suite: 4 tests, OK;
  `integrity_check=ok`, `foreign_key_check=[]`.
- Real `vision_worker.py` subprocesses were exercised by both the Python
  subprocess tests and Playwright: denied plate, approved plate, unavailable
  server, malformed response model and lane mismatch.
- Playwright captured console, page, HTTP >=400 and failed-request events for
  every opened page and asserted zero unexpected failures; only the three
  intentional injected failures (500 ack, 500 cross, 409 cross) were allowed.
- `git diff --check`: exit 0; only benign LF→CRLF warnings for LF files.
- V1–V4 behavior is rechecked by the preserved 115-test baseline plus browser
  coverage and is unchanged; V5 adds only the targeted corrections above.

## L. V6 — real webcam preview and managed worker lifecycle

| ID / area | Resolution | Evidence | Status |
|---|---|---|---|
| **V6-01** webcam preview froze with “Not Responding” | Capture/preview stays on the main thread; OCR and delivery run in bounded threads with latest-frame-only queues. Windows GUI event pumping continues while OCR or HTTP blocks. `q`/`Q`, window close, `stop()`, SIGINT and stop file cleanly shut down with bounded joins. | 13 new deterministic worker tests, including blocked-OCR preview/capture responsiveness, stale-frame dropping, one-time Reader construction, cleanup, error paths and capture-time identity. | **PASS** in mocked tests; physical GUI event loop not directly observable by Playwright. |
| **V6-02** real Gate preview and controls | Loopback-only managed camera endpoints spawn one validated worker; Gate renders only fresh worker JPEGs in an `<img>`, with Start/Stop, device/lane selects, honest phase/status fields and collapsed diagnostics. Camera evidence never drives authorization. | New browser camera UI, lane-switch, disconnect, stop, XSS and mobile blocks; all 19 previous screenshots retained plus 3 new camera screenshots. | **PASS** — browser suite exit 0. |
| **V6-03** one camera, safe switching and cleanup | Manager lock prevents duplicate same-mode starts (`409 CAMERA_ALREADY_RUNNING`); a different lane fully stops the old process before starting the new one. Stop file, bounded terminate/kill fallback, crash/error state and server/`atexit` cleanup release the webcam. | 22 new `tests/test_camera_manager.py` tests with injected processes/clocks/frame providers; no webcam or real Python spawned by tests. | **PASS**. |
| **V6-04** security and provenance | Only validated `webcam:N`, mode, bounded settings and trusted loopback server URL are accepted; no shell, arbitrary argv, camera key, hash or environment in browser responses. Stream uses an ephemeral token; camera readout is supplementary and never starts the simulated workflow. | Manager validation/redaction tests, browser key-leak assertions, camera-key auth regressions and real-hardware status/frame scan. | **PASS**. |

### L.1 Final V6 totals and evidence

| Suite / check | Count | Pass | Fail | Skip | Unexecuted |
|---|---:|---:|---:|---:|---:|
| `python -m unittest discover -s tests -v` (V6 final) | 159 | 159 | 0 | 0 | 0 |
| — `tests.test_live_sync` | 42 | 42 | 0 | 0 | 0 |
| — `tests.test_vision_worker` (68 V1–V5 + 13 V6) | 81 | 81 | 0 | 0 | 0 |
| — `tests.test_camera_manager` (new V6) | 22 | 22 | 0 | 0 | 0 |
| — schema / V4 UAT / V5 UAT | 4 / 7 / 3 | 4 / 7 / 3 | 0 | 0 | 0 |
| `node tests/browser_smoke.js` | 1 scenario suite | PASS, exit 0 | 0 | 0 | 0 |
| Physical printed-plate webcam demo | Not automated | — | — | — | 1 owner-dependent manual demonstration |

- Full Python run: **Ran 159 tests in 47.679s ... OK**.
- Compilation and embedded JavaScript checks: all exit 0.
- Playwright final assertion: zero unexpected console, page, HTTP ≥400 or failed
  request events; only intentionally injected gate failures were tolerated, plus
  expected MJPEG aborts.
- Real hardware smoke through managed endpoints: webcam 0 opened; final status
  `processing`, measured `captureFps=29.86`, `framesCaptured=176`, `ocrRuns=0`.
  MJPEG response was `multipart/x-mixed-replace; boundary=frame` with a real
  51,548-byte JPEG. Stop reported `stopped`; no camera key/hash appeared in
  status or frame bytes. Printed-plate recognition remains unverified.
- SQLite: `integrity_check=ok`, `foreign_key_check=[]`, schema version 5.
- Visual preservation: original style blocks in `index.html`, `portal.html` and
  `StageBoard.html` byte-identical to backup; `FlowBoard.html` differs only by
  `.historical-banner`; SVG and preview PNG byte-identical. `git diff --check`
  exit 0 (benign LF→CRLF warnings only).
- Optional real-camera browser block is gated by
  `PARKPULSE_REAL_CAMERA_TEST=1`; it is not part of the default deterministic
  suite and does not assert plate recognition.
