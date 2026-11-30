# Mapúa ParkPulse — camera-automated functional prototype

This package keeps the original V6.1 ParkPulse visual identity, illustrated basement map, Flow Board artwork and Student/Admin dashboards, and adds the approved camera-automated gate workflow. The Guard is **not** a system user: routine observations come from cameras, and physical guards only report discrepancies that an Administrator records and resolves.

## 1. Windows PowerShell setup (exact local commands)

Open **PowerShell** in this folder. Python 3.11 is required. The commands below use `python`, which is the interpreter available on this machine. On Windows installations with the Python launcher, `py -3` may be used instead.

```powershell
python --version
python -m pip install -r requirements-vision.txt
```

On this development machine, a global install failed because Windows long paths are disabled (`LongPathsEnabled 0`). The free/open-source dependencies were therefore installed into a short external folder. Use that folder in every vision command:

```powershell
$env:PYTHONPATH = 'C:\ppvision'
```

If you need to recreate that folder:

```powershell
python -m pip install --target C:\ppvision -r requirements-vision.txt
$env:PYTHONPATH = 'C:\ppvision'
```

The core web server and dashboards need only the Python standard library. Vision dependencies are optional: if they are missing, the worker fails closed with a clear message and **never** silently switches to synthetic mode.

## 2. Start the demo

```powershell
python seed_demo.py                 # optional: refresh registry, keys and printable assets
python server.py --host 127.0.0.1 --port 3000
```

`--host` now defaults to `127.0.0.1`. It must be given explicitly as `0.0.0.0` for a LAN classroom demo. `--port` (or `PORT`) and `--db` are also accepted.

| Path | Purpose |
|---|---|
| `/` | Role-selection homepage: Student, Gate kiosk, Administrator |
| `/student` | Student portal: availability, basement map, congestion, notices, visit/pass |
| `/gate` | Simulated gate kiosk: plate verification, slot assignment, barrier, crossing |
| `/admin` | Administrator portal: occupancy, corrections, registry, cameras, visits, reports, settings |
| `/flowboard` | 20 screens / 31 arrows; Guard screens are labelled historical artwork |
| `/legacy-board` | Preserved original presentation artwork |

`/guard` and the old Guard APIs return `410`. Gate mutations and the demo-plate helper are restricted to loopback clients; do not expose them publicly. Student and Admin use separate browser-session tokens on the same SQLite server.

### Demo credentials (not real school accounts)

| Portal | Login | Password |
|---|---|---|
| Student | `202600001` | `DemoStudent#26` |
| Administrator | `admin.demo` | `DemoAdmin#26` |

Active plate: `ABC1234` / `STK-2026-001`. Denial-test plate: `ZZZ9999` (unregistered). Expired/revoked examples: `VWX5566`, `YZA7788`, `BCD9900`.

## 3. Printable paper plates

`python seed_demo.py` writes:

- `demo_assets\print_plates.html` — one-page print sheet
- `demo_assets\plates\*.svg` — individual plate images, including `ZZZ9999`
- `demo_assets\stickers\*.svg` — sticker ID cards
- `demo_plates.json` — OCR normalization hints only; **not** an authorization table

Open the print sheet in a browser and print at **100% scale** on white paper. Do not use “fit to page”. For reliable camera reading:

- Hold the sheet flat, about 30–50 cm from the webcam, with the plate fully inside the guide region.
- Use even, diffuse light. Avoid direct glare, backlight and shiny laminates.
- Keep the plate level and the text unobstructed. If the whole frame is used, avoid a busy background.
- Print `ZZZ9999` as the unregistered test plate. It should be read confidently but denied by the **server**, not rejected locally because of registry bias.

Sticker validity is always checked in the registry, so a physical sticker scan is **not** required for the paper-plate prototype. If a sticker ID is typed, it must match the vehicle linked to the plate.

## 4. Real webcam paper-plate OCR

The paper-plate mode reads printed text directly from webcam frames. It does **not** require YOLO vehicle detection and does not silently fall back to synthetic events.

### Verify dependencies and the model first

Run these commands in the same PowerShell session before claiming that the
physical webcam path works. The Python tests use deterministic substitutes and
pass even when these optional packages are absent; that is software coverage,
not optical validation.

```powershell
$env:PYTHONPATH = 'C:\ppvision'
python -c "import cv2, numpy, torch, torchvision, ultralytics, easyocr; print('cv2', cv2.__version__); print('numpy', numpy.__version__); print('torch', torch.__version__); print('torchvision', torchvision.__version__); print('ultralytics', ultralytics.__version__); print('easyocr', easyocr.__version__)"
python -c "import hashlib,pathlib; p=pathlib.Path('demo_assets/models/yolov8n.pt'); print(p, p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest().upper())"
python -c "from ultralytics import YOLO; m=YOLO('demo_assets/models/yolov8n.pt'); print('YOLO classes', len(m.names))"
```

Verified values on this machine: cv2 5.1.0, numpy 2.4.6, torch 2.15.0+cpu,
torchvision 0.29.2+cpu, ultralytics 8.4.220, easyocr 1.7.2; the model is
6,549,796 bytes with SHA-256
`F59B3D833E2FF32E194B5BB8E08D211DC7C5BDF144B90D2C8412C47CCFC83B36` and loads
with 80 classes. Webcam index 0 opens at 640×480; indexes 1–3 failed.

```powershell
$env:PYTHONPATH = 'C:\ppvision'
python vision_worker.py --source webcam:0 --paper-plate `
  --device-id CAM-ENTRANCE --camera-type entrance --lane entrance --server http://127.0.0.1:3000 `
  --paper-confirm-frames 2 --min-confidence 0.6
```

Optional framing and preview:

```powershell
python vision_worker.py --source webcam:0 --paper-plate `
  --paper-roi 0.10,0.25,0.90,0.75 --preview `
  --device-id CAM-ENTRANCE --camera-type entrance --lane entrance --server http://127.0.0.1:3000
```

`--paper-roi` accepts normalized `x1,y1,x2,y2` values from `0` to `1`, or pixel values when any coordinate is greater than `1`. The worker sends only the recognized plate, confidence and provenance to the local server; camera keys are never logged.

### Other source modes

Replay a recorded clip (always labelled replay/simulated):

```powershell
python vision_worker.py --source clip:demo_assets\sample.mp4 --mode replay --paper-plate `
  --device-id CAM-ENTRANCE --camera-type entrance --lane entrance --server http://127.0.0.1:3000 `
  --paper-confirm-frames 1 --max-frames 1
```

Still-image check. Export a printable SVG plate to PNG first, then point the worker at the PNG:

```powershell
python vision_worker.py --source demo_assets\plates\ABC1234.png --mode replay --paper-plate `
  --device-id CAM-ENTRANCE --camera-type entrance --lane entrance --server http://127.0.0.1:3000 `
  --paper-confirm-frames 1 --max-frames 1
```

Synthetic classroom fallback (explicitly labelled, never presented as live):

```powershell
python vision_worker.py --source synthetic --device-id CAM-ENTRANCE `
  --camera-type entrance --lane entrance `
  --server http://127.0.0.1:3000 --plate ABC1234 --once
```

Use `--plate ZZZ9999` with the synthetic source to demonstrate server-side denial. Live and replay source modes are never generated by the synthetic command.

A synthetic **exit** must declare the exit camera role and lane explicitly (an
active visit is required before an exit read can be approved):

```powershell
python vision_worker.py --source synthetic --device-id CAM-EXIT `
  --camera-type exit --lane exit --server http://127.0.0.1:3000 `
  --plate ABC1234 --once
```

### Camera keys, effective role and lane (V4)

`python seed_demo.py` generates keys for the four seeded cameras into the
gitignored `camera_keys.json`. Only SHA-256 hashes are stored in SQLite; Admin
listings show `[redacted]` and no response returns a plaintext key. Cameras
registered later through Admin → Cameras also receive a locally generated key.
To provision or rotate a key for an existing camera from PowerShell:

```powershell
$login = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:3000/api/auth/login' -ContentType 'application/json' -Body '{"username":"admin.demo","password":"DemoAdmin#26","portal":"staff"}'
$headers = @{ Authorization = 'Bearer ' + $login.token; 'Content-Type' = 'application/json' }
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:3000/api/admin/cameras' -Headers $headers -Body '{"action":"provision_key","id":"CAM-EXIT"}'
```

The worker reads `camera_keys.json` for its `--device-id` unless `--api-key` is
supplied; never paste a key into source, docs, chat or screenshots. Known IDs
(`CAM-ENTRANCE`, `CAM-EXIT`, `CAM-QUEUE`, `CAM-BAY-UPPER`) have inferred roles,
but an explicit `--camera-type exit --lane exit` is authoritative and a
contradictory device/lane pair fails before any event is sent. At startup the
worker prints the effective **Device**, **Type** and **Lane** in its banner so
the operator can confirm the configuration before showing a plate.

The worker exits with code `0` when a server decision (including a structured
denial) was delivered and parsed; malformed configuration, missing/incorrect
camera keys, HTTP 400/401 and exhausted transport retries exit nonzero. A
structured `409 LANE_BUSY` is a **delivered server decision**, not a transport
failure: it is printed and is not retried as if the request never arrived.
Transport failures retry the same frozen observation identity with bounded
attempts.

## 5. Gate kiosk workflow and V2 live lifecycle

The authoritative demo flow is **live webcam recognition → registry/enrollment
and sticker check → automatic bay assignment → simulated barrier raise →
simulated crossing → inferred parking → Student/Admin sync → authorized exit →
simulated exit crossing → slot release**. A live plate read may drive simulated
physical steps; the reverse labels are never invented.

1. Start `python server.py --host 127.0.0.1 --port 3000`, then open `/gate` in a
   browser tab and leave it open.
2. Start the entrance worker and show the printed `ABC1234` plate:

   ```powershell
   $env:PYTHONPATH = 'C:\ppvision'
   python vision_worker.py --source webcam:0 --paper-plate `
     --device-id CAM-ENTRANCE --camera-type entrance --lane entrance --server http://127.0.0.1:3000 `
     --paper-confirm-frames 2 --min-confidence 0.6
   ```

3. The decision appears in the already-open kiosk through server-authoritative
   state. **Do not type the plate again and do not use a second authorization.**
   A live OCR approval is advanced automatically: the kiosk acknowledges the
   simulated barrier raise, then confirms the simulated crossing and auto-parks
   the bay. Manual **Acknowledge barrier raise** / **Simulate crossing** controls
   remain available for manual or synthetic reads; their 3-second countdown can
   be cancelled by changing lane, clearing the form, expiry, or a server error.
4. Confirm Student count increases by one and Admin occupancy agrees. Stop the
   entrance worker with `Ctrl+C`. In `/gate`, switch to the **exit** lane, then
   start the exit worker and show `ABC1234` again:

   ```powershell
   $env:PYTHONPATH = 'C:\ppvision'
   python vision_worker.py --source webcam:0 --paper-plate `
     --device-id CAM-EXIT --camera-type exit --lane exit `
      --server http://127.0.0.1:3000 `
     --paper-confirm-frames 2 --min-confidence 0.6
   ```

5. The exit authorization autosyncs and the kiosk completes the simulated exit
   crossing automatically. The bay is released and both portals return to their
   previous counts.

The page is explicitly labelled **Simulation only**. No physical barrier,
vehicle, crossing sensor, or second human operator is part of this prototype.
Camera `CROSSING` events must carry an `authorizationId` and `simulated=true`;
actual crossing is explicitly rejected with `"Only simulated crossing is
supported by this prototype"`. Every state-changing camera event must include an
explicit `eventId` and integer `observedAt`; a live `PLATE_READ` must declare
`simulated=false`. A structured `LANE_BUSY` (HTTP 409) is a delivered server
decision, not a transport failure; the worker does not retry it as if the request
never arrived. Transport failures retry with a bounded event identity and resend
the original observation payload. Exact replays of an approved or denied
`eventId` return the stored decision without another visit, flag, bay, command
or event; conflicting reuse is rejected with HTTP 409. Only one actionable
approval per lane is permitted.

The kiosk keeps in-flight, retrying and confirmed operations separate. It retries
transient acknowledgement/crossing failures with bounded backoff and a stable
crossing `requestId`, ignores slow lane/auth responses after a lane change, and
only reports auto-parking or slot release when the crossing response actually
confirmed them. Application-level `ok:false` responses stop automatic recovery;
disabled `auto_confirm_parking` / `auto_release_bay` settings are never reported
as completed simulation aids.

Manual entry and synthetic plate read are labelled fallbacks for a keyboard
demo. They are never used to compensate a live camera authorization. Admin →
Settings controls `auto_confirm_parking`, `auto_release_bay`,
`require_sticker_scan` and `authorization_ttl_seconds`. Camera keys stay in
gitignored `camera_keys.json` and are read by the worker/server; browser clients
never receive them.

### Managed live camera (V6/V7, recommended demo path)

For a single-machine demo, run `START_PARKPULSE.cmd` from this folder. It starts
the server on `http://127.0.0.1:3000`, adds `C:\ppvision` to `PYTHONPATH` when
present, and ensures the managed worker is stopped when the window closes. Open
`/gate`, choose the webcam and lane in the camera strip, then click **Start local
webcam**. The server starts exactly one fixed-argument worker; the preview is a
real MJPEG stream of that worker's newest frame. Click **Stop webcam** or switch
Entrance/Exit in either lane control to release the camera before starting the
other lane. Camera keys remain in gitignored `camera_keys.json`; the browser
never receives them.

**V7 preview behavior:** the preview is marked **Connected** only after a real
image frame loads. If a preview request fails transiently (for example HTTP 503
while the worker is starting), the kiosk keeps the same worker session, shows a
disconnected/reconnecting state, and retries with bounded backoff. It does not
restart the worker for a transient preview fetch failure. Stopping or replacing
a worker invalidates old stream sessions so stale MJPEG connections cannot
receive frames from a new lane/session.

The camera strip reports the worker's real state (`Opening camera`, `Loading
recognition models`, `Ready`, `Scanning plate`, `Processing recognition`,
`Plate recognized`, `Access granted`, `Access denied`, `Camera unavailable`,
`Recognition error`, `Server communication error`), plate/confidence/result/bay/
zone, and measured capture FPS/OCR latency in the collapsible diagnostics. A
stale frame or stream error changes the status to `Disconnected` and clears the
image; it never synthesizes a frame or authorization. Plate, decision, bay/zone
and crossing remain authoritative in the existing Gate panel and Student/Admin
sync; barrier and crossing are still simulated.

**V7 preview/ROI:** the desktop preview is a responsive ~4:3 frame with
`object-fit: contain`, and a dashed guide shows the configured OCR ROI. The ROI
is a guide for positioning; the worker applies the configured ROI during OCR
processing. Default V7 CPU-oriented settings favor responsiveness: 960x720
capture, ROI `0.08,0.12,0.92,0.88`, `paper_upscale=1.5`, and
`paper_ocr_passes=otsu`.

The manual worker commands in section 5 remain available for troubleshooting. Do
not run a manual worker and the managed camera at the same time: webcam index 0
can be owned by only one process. The optional command-line preview also stays
responsive while OCR runs; `q`/`Q` or closing its window stops it cleanly.

### Availability definitions used across the UI (V4)

There is one authoritative availability contract in `server.py`
(`compute_bay_counts` / `_bay_is_assignable`). A bay is **assignable** only when
its status is `free`, it has no `assigned_visit_id`, no active visit
(`hold`/`active`/`exiting`/`review`) and no open discrepancy flag. In the public
summary and Student dashboard, **available** means assignable; the legacy
two-state **occupied** value means *unavailable* (everything not assignable),
not merely a bay whose status column says `occupied`. Held/reserved, disputed,
blocked and unknown bays are reported as separate additive fields and are never
counted as freely assignable. `vehiclesInside` is derived from opening inventory
plus confirmed inward/outward movements; it is not a slot-sensor reading.

The public summary, Student dashboard and basement map, zone summaries, Gate
kiosk, Admin overview/inventory, reports/exports and authorization decisions all
consume this same server contract. When no bay is assignable, authorization is
denied with `NO_BAYS_AVAILABLE` / `NO_ELIGIBLE_BAY` and nothing is reserved.

### V4 UAT state at a glance

The V4 UAT corrections are complete in the working tree: bay ownership is
authoritative across entry, confirm-parking/exit, hold cancellation, Admin
corrections/opening, legacy state, bay observations, discrepancy resolution and
expiry recovery; every operational camera event requires `X-Camera-Key`;
registry and settings writes validate before saving; non-plate camera events
receive early identity/provenance/idempotency receipts; the Student dashboard
shows a compact **My parking assignment** panel with a narrow dashed SVG overlay
(`Reserved` / `Parked` / `Exiting`, cleared after exit); and the Gate/Admin
layouts were refined without replacing the original visual identity.

## 6. Evidence and provenance

| Evidence class | Example | Meaning |
|---|---|---|
| Live recognition | `sourceMode=live`, `source=webcam`, `evidence_type=live_ocr` | Text read from the physical webcam frame; printed paper plate is live camera evidence |
| Replay | `sourceMode=replay`, `source=video` or `still` | Recorded/still image; simulated for gate decisions |
| Synthetic | `sourceMode=synthetic`, `source=synthetic` | Generated demo value; simulated |
| Manual | `sourceMode=manual`, `source=manual` | Typed in the kiosk; simulated |
| Simulated crossing / barrier | `evidence_type=simulated_crossing` / `simulated_barrier` | Kiosk acknowledgement, not a real sensor |
| Inferred parking | `evidence_type=inferred_parking` | Parking inferred from an authorized crossing, not seen by a bay camera |
| Real bay evidence | `evidence_type=bay_camera` | Bay camera observation |
| Inferred release | `evidence_type=inferred_release` | Bay release inferred from an exit crossing |
| Historical artwork | FlowBoard/StageBoard Guard screens | Reference only; no live Guard route or account |

`sourceMode`, `source`, `simulated`, `evidence_type`, `recognitionSource` and
`barrierSimulated` are separate fields. A live plate decision can therefore have
`simulated=false` while its barrier command has `barrierSimulated=true`; the
crossing event remains `simulated_crossing`, and parking/release are inferred.
A valid-looking unregistered plate with high OCR confidence is forwarded to the
server and denied there; OCR normalization never rewrites `O` to `0` or `I` to
`1` to match the registry. Camera credentials are server/worker-side only.

## 7. Safety and limitations

* SQLite (`parkpulse.db`) is the authority. Generated DB, keys, plate sheets, assets and screenshots are gitignored; they must be regenerated locally.
* Gate state is polled roughly every 1.5 s; Student/Admin poll roughly every 650 ms. This is polling, not push. Backgrounded tabs may lag.
* This is a classroom demonstration prototype, **not** an institutional production system. No TLS, no CSRF token, no central identity provider, no rate limiting, and no real student data. Use only the demo credentials.
* Camera keys are generated into gitignored `camera_keys.json`. Never paste them into source, docs, chat or screenshots. `python seed_demo.py --force` rotates them.
* Published Replit deployments can use ephemeral file systems. Do not claim persistence across redeployments or multiple instances.
* `PROGRESS.md` is the continuation record. Do not commit or push without the owner's explicit permission. When the owner does commit, include every required untracked source file listed there; CI references them.
* Ultralytics YOLOv8 is AGPL-3.0; review `ATTRIBUTION.md` before redistribution or network deployment.
* **Not validated:** physical printed-plate recognition from the actual webcam.
  The software path is implemented and deterministic-tested; the owner must do
  the optical demo with a printed sheet, even lighting and webcam index 0.
* No physical barrier, crossing sensor, vehicle detector or bay slot sensor is
  controlled or claimed. Paper-plate mode deliberately runs OCR without YOLO
  vehicle detection; barrier/crossing/parking/release remain labelled simulation
  aids. No real hardware test result is implied by the passing Python suite.

## 8. Tests

```powershell
python -m py_compile server.py db_schema.py demo_data.py seed_demo.py import_legacy.py vision_worker.py camera_manager.py tests\test_live_sync.py tests\test_vision_worker.py tests\test_camera_manager.py tests\test_schema_migration.py tests\test_uat_v4.py tests\test_v5_uat.py
python -m unittest discover -s tests -v
python -m unittest tests.test_uat_v4 -v
python -m unittest tests.test_v5_uat -v
node --check tests\browser_smoke.js
npm install --no-save playwright@1.55.0
npx playwright install chromium
node tests\browser_smoke.js
```

Vision-only checks on this machine:

```powershell
$env:PYTHONPATH = 'C:\ppvision'
python -m unittest tests.test_vision_worker -v
```

The Python suite covers the SQLite HTTP API, enrollment/sticker denials, authoritative gate state, schema v5 migrations, lane concurrency, expiry recovery, idempotent ack/cross, validation and provenance, camera keys, paper-plate OCR logic, bounded worker delivery retries, source labelling, early transport replay resolution, exact denial replay, explicit event identity/provenance, frozen worker observations, disabled simulation-assistance reporting and preserved artwork, the V4 UAT regressions for bay ownership, one availability contract, camera-key authentication, registry/settings validation, non-plate event receipts and Student assignment payloads, plus V5 non-overlapping occupancy classification and synthetic delivery-status regressions. Browser E2E evidence is produced by `tests/browser_smoke.js` (homepage/FlowBoard, denied and approved gate cycles, authenticated live camera entry→auto-park→exit→slot-release with no manual reauthorization, transient ack/crossing recovery, stale response rejection, safe DOM rendering, Student assignment display, Gate automation-first panel, valid elapsed-time rendering, non-overlapping counts, unrelated-denial separation, full-width Admin registry, all Admin tabs at three viewports, real worker CLI flows and cross-system count agreement). V6/V7 add deterministic real-localhost-preview, lane-switch, disconnect, stop, 503-then-success reconnect, ROI guide, generation-bound stream sessions, newest-frame OCR consumption, and XSS/mobile camera blocks. Screenshot and evidence details are in `QA_SUMMARY.md` and `V4_UAT_ACCEPTANCE_REPORT.md`. Current Python total: **161 tests, all passing** (42 live-sync/API, 81 worker, 24 camera manager, 4 schema migration, 7 UAT V4, 3 V5 classification); zero failures or skips. Physical printed-plate webcam recognition remains an owner-dependent manual check and is not claimed by these suites.

### QA checklist for your presentation

- [ ] Homepage shows Student, Gate kiosk and Administrator portals; no Guard login
- [ ] `/flowboard` shows 20 nodes, 31 arrows, the historical Guard banner, and a working Gate kiosk live overlay
- [ ] `/legacy-board` retains the original screen artwork; basement map SVG is unchanged
- [ ] Student and Admin sign in independently; shared counts agree
- [ ] Kiosk denies `ZZZ9999` without a slot or barrier raise
- [ ] Paper plate `ABC1234` is read from the webcam, appears in the open kiosk, assigns a slot, and completes the simulated crossing without manual plate re-entry or a second authorization
- [ ] Exit recognition performs the same autosync/cross flow and releases the slot; Student count returns to its previous value
- [ ] Replaying the same entry `eventId` after the completed exit returns the original decision without another visit or movement
- [ ] A missing `eventId`/`observedAt`, contradictory live provenance, or reused identity with a different plate/device/lane is rejected
- [ ] Admin can create a registry record, view cameras and visits, change settings, correct a space, and resolve a discrepancy
- [ ] Admin notice appears on the Student view; reports and analytics still work
- [ ] Worker banner shows the expected Device / Type / Lane, including `CAM-EXIT` with `--camera-type exit --lane exit`
- [ ] A keyless or wrong-key event is rejected with `401`; a structured `409 LANE_BUSY` is shown as a decision, not a transport error
- [ ] Student dashboard shows a compact assignment panel with `Reserved` / `Parked` / `Exiting`, a narrow dashed map overlay, and clears after exit
- [ ] Admin correction or bay observation cannot steal a bay owned by an active visit
- [ ] Malformed registry dates or settings are rejected with `4xx` and previous values remain intact
- [ ] Exact `BAY_OBSERVATION` / `QUEUE_OBSERVATION` / `CROSSING` / `TURN_AWAY` replays do not add flags, samples or movements
- [ ] Gate counts distinguish confirmed occupied, reserved/held, unavailable/disputed and vehicles inside; a parked visit is not also shown as reserved
- [ ] A later unrelated denial does not replace an approved vehicle's plate, reason, bay, zone or workflow in the Gate kiosk
- [ ] Elapsed times read `N min/hr/day ago`; missing or malformed timestamps read `not recorded`, with no `NaN hr ago` or `Invalid Date`
- [ ] An undelivered one-shot synthetic decision exits nonzero without `-> None`, while a delivered denial exits `0` with an explicit reason
- [ ] Admin registry is full-width with unwrapped IDs/plates and an **Add registry record** toggle; editing and validation still work
- [ ] No synthetic fallback occurs when vision dependencies or the camera are missing

## 9. Troubleshooting

| Symptom | Check |
|---|---|
| `webcam:0` will not open | Index 0 is the built-in USB camera on this machine; indexes 1–3 failed. Close other camera apps and retry. |
| Live preview says `Camera unavailable` or `Disconnected` | Check that no manual worker or other app owns the camera, that the server is running from this folder, and that `C:\ppvision` is on the server's `PYTHONPATH`. The camera strip shows the worker's exact error; it never shows a fake frame. |
| Managed camera start returns `CAMERA_ALREADY_RUNNING` | Stop the current camera or use the Gate lane switch. Only one worker may own webcam 0; switching lanes stops the old worker before starting the new one. |
| OpenCV preview freezes or says “Not Responding” | Use the V6 managed camera path or a current worker with threaded OCR. `q`/`Q`, window close, `Ctrl+C` and the managed stop file now shut down cleanly; do not kill the process while it owns the camera. |
| `ultralytics`/`easyocr` import error | Set `$env:PYTHONPATH='C:\ppvision'` in the **same PowerShell session** as the worker command. |
| Worker exits with code `2` | Read the banner/error: conflicting `--device-id` / `--camera-type` / `--lane`, malformed `--config`, missing dependencies, HTTP `400`/`401` or exhausted transport retries are intentional nonzero exits. Do not expect synthetic fallback. |
| Plate not recognized | Reprint at 100%, flatten the sheet, diffuse the light, tighten `--paper-roi`, lower `--min-confidence` slightly, and raise `--paper-confirm-frames` for stability. |
| Camera event rejected `401` | The `X-Camera-Key` must come from gitignored `camera_keys.json` for that exact device ID; provision/rotate with Admin → Cameras or the `provision_key` example above, then restart the worker. |
| Camera event rejected `400` | Check `eventId`, `source`, `sourceMode`, `observedAt`, device role and lane consistency. The server rejects stale, future and contradictory payloads. Confirm the startup banner's Type/Lane for exit reads. |
| Exit read appears in the entrance lane | Use `--device-id CAM-EXIT --camera-type exit --lane exit` (webcam or synthetic) and switch `/gate` to Exit before showing the plate. Contradictory flags exit before any network request. |
| Structured `409 LANE_BUSY` printed by the worker | Expected lane contention: the decision was delivered. Clear/finish the current authorization and retry with a **new** `eventId`; do not treat it as a lost request. |
| Admin correction rejected with `409 Active visit owns this bay` | Expected ownership guard. Close/turn away the visit before releasing the bay; the attempt is recorded as a discrepancy. |
| Gate kiosk shows no decision | Keep the tab open; it polls every 1.5 s. Check that the worker targets the same `--server` and lane. |
| Port already in use | Stop the previous server cleanly or pass another `--port`. |
| `410` on `/guard` | Expected: Guard is retired. FlowBoard/StageBoard Guard artwork is historical only. |
| Browser tests cannot find Chromium | Run `npx playwright install chromium` (add `--with-deps` on Linux CI). |
| Registry create/update rejected with `400`/`409` | Dates must be real calendar `YYYY-MM-DD` with `effectiveTo` on/after `effectiveFrom`; plate (`LLLDDDD`) and sticker (`STK-YYYY-NNN`) must be supplied together and be unique. Registry rows are distinct from portal accounts. |
| Settings rejected with `400` | `queue_bands` needs exactly `LOW`/`MODERATE`/`HEAVY` as ordered, continuous integer pairs; booleans and `pilot_notes` are typed-checked. Previous settings are preserved; a `QUEUE_OBSERVATION` still works. |
| Repeated camera observation has no new flag/sample | Expected V4 receipt behavior: exact `eventId` replay returns the stored decision; reuse with a different bay/visit/count conflicts with `409`. |
| Stale counts | Sign in again or reset: Admin → Settings/Reset, or `python seed_demo.py --force` only when you intend to regenerate keys. |

## 10. Clean exit

For the managed camera, click **Stop webcam** or close `START_PARKPULSE.cmd`;
the server writes the worker stop file, waits briefly, then terminates only if
needed, and the worker releases the camera. For manual CLI workers, press
`Ctrl+C` in the server and each worker terminal. Do not kill the process or
close the laptop with the camera open. Close browser tabs afterward. No physical
gate, barrier or university account is affected.

Created by Group TTLDLR: Taruc, Tan, Laguador, Dalog, Lozano, Ruanes — IE103-2-AC2.


## V9 demonstration refinements

- Keep your existing SQLite database and local camera keys; do not reset or reseed just to upgrade.
- On Windows, the managed webcam prefers DirectShow automatically and falls back to the default backend if opening fails. The paper mode defers heavyweight OCR imports until its recognition thread starts. Actual startup and OCR latency depend on the device; use the Gate diagnostics and retest accuracy on your laptop.
- Admin → Registry: add a student with an initial password and matching confirmation (8–128 characters). The student ID is the username. Existing registry-only records can use Create login. Reset password revokes existing sessions. Disable login affects portal access; enrollment and sticker validity remain the separate gate authorization rules.
- Gate: authorize via actual OCR; the simulated barrier opens and the kiosk waits five seconds after acknowledgement before confirming simulated crossing. Voice announcements are optional; use Test voice once to permit browser audio if required. Speech uses available browser/OS voices and never changes authorization.
- Congestion: Admin → Congestion → Start congestion simulation. Each signed-in student selects Simulate arrival on their own Student page. Waiting counts are shared, not extra parking allocations. One waiting record per student/plate, removed by confirmed entrance, cancellation, expiry (15 minutes) or stopping the simulation. The normal camera-observation stream remains separate; ending simulation restores its display. Four vehicles are needed for the default Heavy threshold.
- Multi-laptop demonstration on a trusted private network only: run the server with `python server.py --host 0.0.0.0 --port 3000`, then open `http://<host-LAN-IP>:3000/student` on the other laptops. Use the host's local Gate page for webcam controls. Do not expose this classroom HTTP demo to the public internet or use real university passwords. Return to the default loopback binding after the demo.
- Reports omit unmeasured sustainability outcomes. Historical occupied-space charts use recorded V9 occupancy snapshots; old events without a trustworthy snapshot are not represented as historical measurements.

Physical acceptance still requires a local Windows webcam, spoken audio, a multi-laptop session and a visual check at the presentation screen resolution. No physical barrier, crossing or bay sensor is claimed.

## V10 cloud hosting (Render)

Deploy the repository's render.yaml using Render New Blueprint; choose the V10 branch
until its audit is complete, then main. The Blueprint uses the free Python web service
and a free PostgreSQL instance in Singapore. Enter a new unique administrator password
(12–128 characters); Render generates the gate key. The account name is admin.demo.
Seeded student logins receive random inaccessible passwords; use Registry → Reset password
to set individual demo credentials. Do not use real university accounts or data.

The cloud database starts as a separate demonstration registry, not a copy of your
local database. V9 local mode remains unchanged. PostgreSQL persists committed SQLite
snapshots, including visits and accounts, across service restarts. This is intended
for a small classroom demonstration only. Free PostgreSQL expires after 30 days;
export reports and arrange durable database backup or migration before expiry.
The free web service can sleep after inactivity. No local camera images are uploaded.

For the webcam, pull V10 on just the gate laptop and run START_CLOUD_GATE.cmd.
Enter the HTTPS Render URL and the PARKPULSE_GATE_KEY from Render Environment
(private, never commit or share it with students). Open http://127.0.0.1:3001/gate.
The existing camera preview and OCR worker run locally; only JSON observations
are forwarded over HTTPS. Student and Admin use the Render website, not localhost.
The public hosted /gate page only explains this setup. Camera hardware endpoints
are never available in the cloud. Gate requests require the private bridge key.
Do not expose the local bridge port; it binds only to loopback.
Change the admin password or generated gate key in Render Environment and redeploy
to rotate them. Rotation invalidates admin sessions if password changed.
Cloud DB backups require a PostgreSQL backup of parkpulse_snapshot (reports are
not a complete backup). Do not use the local reset function on the shared demo
except intentionally with administrator permission.

Local mode: START_PARKPULSE.cmd, original database and demo credentials remain
separate. Cloud deployment and webcam performance must be verified after deployment.


## V11 browser Gate and demo convenience

Hosted /gate supports administrator sign-in, browser webcam permission and in-browser
Tesseract.js OCR in an isolated sandbox frame. It requires HTTPS, internet access for
OCR assets, and a reasonably capable laptop. Frames are processed by the browser;
only recognized plate observations are sent to ParkPulse. The existing local bridge
remains available. Browser observations are operator-authorized, not proof that a
physical vehicle crossed. The barrier and crossing remain simulated.

Use one Gate kiosk per lane. Hold the plate until recognized, remove it completely,
and wait for rearming before presenting another plate. The local paper OCR now also
suppresses a delivered plate until multiple missed reads. A real later entrance
attempt still undergoes normal duplicate-visit authorization.

Admin Registry → Set demo passwords (3–10) lets the administrator choose a private
prefix and set the remaining seeded accounts to prefix + their account number.
This resets their sessions and does not change student 1, 2, or any new student.
Do not reuse real university passwords. No publicly active passwords are set by
a code deployment.


### V12 hosted classroom demonstration

The hosted Gate opens without an administrator login. Press **Start camera** and grant browser camera permission. An automatically generated browser capability limits acknowledgment, crossing and state to that kiosk's own transactions. This is a public demonstration, not a production access-control system; use fictitious student and plate records only. Existing enrollment, sticker, capacity, entry/exit, crossing delay, and local bridge rules remain authoritative. In Admin Registry, use **Save registry details** for enrollment/sticker changes, and **Reset password & enable login** to set a new password (8–128 characters). Sign in to Student with the displayed student number and the new exact password. No credentials are published or reset globally.

### V12 OCR hotfix

The browser loads pinned OCR library, worker, WASM and language data from the same ParkPulse host. Render prefetches the assets at build time (`python ocr_assets.py`); older build settings can fetch them on demand from the npm registry. The browser no longer needs access to a third-party CDN. The gate shows model loading progress and explicit retry errors. The webcam image is still processed only in the browser.
