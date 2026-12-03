const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const crypto = require("node:crypto");
const os = require("node:os");
const path = require("node:path");
const fs = require("node:fs");
const { chromium } = require("playwright");

const port = 8766;
const base = "http://127.0.0.1:" + port;
const dbPath = path.join(os.tmpdir(), "parkpulse-browser-smoke-" + process.pid + ".db");
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const ADMIN_TABS = [
  "overview", "spaces", "verify", "flags", "logs", "congestion",
  "analytics", "reports", "settings", "registry", "cameras", "visits",
];

function isExpectedMjpegAbort(status, url, failureText = "") {
  // An MJPEG <img> request is deliberately aborted whenever the kiosk clears
  // its src on stop or disconnect. Only those aborts are intentional.
  if (status !== 0 || typeof url !== "string" || !url.startsWith(base)) return false;
  let pathname;
  try { pathname = new URL(url).pathname; } catch { return false; }
  if (pathname !== "/api/gate/camera/preview.mjpg") return false;
  return /ERR_ABORTED|aborted/i.test(failureText || "");
}

function isIntentionalFailure(status, url, failureText = "") {
  if (typeof url !== "string" || !url.startsWith(base)) return false;
  let pathname;
  try { pathname = new URL(url).pathname; } catch { return false; }
  return isExpectedMjpegAbort(status, url, failureText) ||
    (status === 500 && (pathname === "/api/gate/ack" || pathname === "/api/gate/cross")) ||
    (status === 409 && pathname === "/api/gate/cross");
}

function isIntentionalConsoleError(message) {
  const text = message.text();
  if (!/Failed to load resource/i.test(text)) return false;
  const url = message.location()?.url || "";
  return isIntentionalFailure(500, url) || isIntentionalFailure(409, url) ||
    isIntentionalFailure(0, url, text);
}

async function main() {
  const keyPath = path.join(__dirname, "..", "camera_keys.json");
  const originalKeyFile = fs.readFileSync(keyPath, "utf8");
  const keys = JSON.parse(originalKeyFile);
  const trackedPages = [];
  let adminBearer = null;
  let studentBearer = null;
  let uatCameraId = null;

  function watchPage(page, label) {
    const issues = [];
    page.on("console", message => {
      if (message.type() !== "error" || isIntentionalConsoleError(message)) return;
      const text = String(message.text() || "");
      const loc = String(message.location()?.url || "");
      if (label.includes("camera-reconnect") && text.includes("503") && (text.includes("/api/gate/camera/preview.mjpg") || loc.includes("/api/gate/camera/preview.mjpg"))) return;
      issues.push(`console: ${text} @ ${loc || "unknown"}`);
    });
    page.on("pageerror", error => issues.push(`pageerror: ${error.message}`));
    page.on("response", response => {
      if (response.status() >= 400 && !isIntentionalFailure(response.status(), response.url())) {
        const url = String(response.url() || "");
        if (label.includes("camera-reconnect") && response.status() === 503 && url.includes("/api/gate/camera/preview.mjpg")) return;
        issues.push(`HTTP ${response.status()}: ${url}`);
      }
    });
    page.on("requestfailed", request => {
      const failureText = request.failure()?.errorText || "";
      if (isIntentionalFailure(0, request.url(), failureText)) return;
      issues.push(`requestfailed: ${request.url()} (${failureText || "unknown"})`);
    });
    trackedPages.push({ label, issues });
    return issues;
  }

  async function openPage(context, label) {
    const page = await context.newPage();
    watchPage(page, label);
    return page;
  }

  async function shot(page, name, fullPage = false) {
    await page.screenshot({ path: name, fullPage });
  }

  async function assertViewport(page, label, selectors = []) {
    const metrics = await page.evaluate(() => ({
      width: window.innerWidth,
      documentWidth: document.documentElement.scrollWidth,
      bodyWidth: document.body.scrollWidth,
    }));
    assert(metrics.documentWidth <= metrics.width + 1 && metrics.bodyWidth <= metrics.width + 1,
      `${label} horizontal overflow: ${JSON.stringify(metrics)}`);
    for (const selector of selectors) {
      assert(await page.locator(selector).first().isVisible(), `${label}: ${selector} must be visible`);
    }
  }

  // Detail sections intentionally hide provenance/history/fallback on the Gate
  // kiosk. Tests reveal the owning <details> (and switch to Detailed view when
  // needed) before asserting visibility.
  async function reveal(page, selector) {
    const locator = page.locator(selector).first();
    await locator.waitFor({ state: "attached", timeout: 15000 });
    await locator.evaluate(node => {
      if (document.body?.dataset?.kioskView === "standard") {
        document.querySelector('[data-kiosk-view="detailed"].view-tab')?.click();
      }
      for (let parent = node.parentElement; parent; parent = parent.parentElement) {
        if (parent.tagName === "DETAILS") parent.open = true;
      }
    });
  }

  async function openDetailedGate(page) {
    const view = await page.evaluate(() => document.body?.dataset?.kioskView || "");
    assert.equal(view, "standard", "Gate kiosk must default to Standard view");
    assert.equal(await page.locator('[data-kiosk-view="standard"].view-tab').getAttribute("aria-pressed"), "true");
    await page.locator('[data-kiosk-view="detailed"].view-tab').click();
    assert.equal(await page.evaluate(() => document.body?.dataset?.kioskView || ""), "detailed", "Detailed view toggle must activate");
    assert.equal(await page.locator('[data-kiosk-view="detailed"].view-tab').getAttribute("aria-pressed"), "true");
  }

  async function assertNoBadDates(page, label) {
    const text = await page.evaluate(() => document.body.innerText);
    assert(!text.includes("NaN hr ago"), `${label} must never render NaN hr ago`);
    assert(!text.includes("Invalid Date"), `${label} must never render Invalid Date`);
  }

  async function checkAdminTab(page, tab, label) {
    await page.locator(`[data-admin="${tab}"]`).first().click();
    await page.waitForFunction(() => {
      const content = document.querySelector(".admin-content");
      return content && (content.innerText || "").trim().length > 20;
    }, null, { timeout: 15000 });
    if (tab === "registry") await page.locator("#newStudentId").waitFor({ timeout: 15000 });
    if (tab === "cameras") await page.locator("#newCamId").waitFor({ timeout: 15000 });
    if (tab === "visits") await page.waitForFunction(
      () => document.querySelector(".admin-content")?.innerText.includes("Gate visits"),
      null, { timeout: 15000 });
    if (tab === "settings") await page.locator("#autoConfirmParking").waitFor({ timeout: 15000 });
    if (tab === "reports") await page.locator('[data-action="export"]').waitFor({ timeout: 15000 });

    const box = await page.evaluate(() => {
      const content = document.querySelector(".admin-content");
      const panels = [...document.querySelectorAll(".admin-content .panel")];
      return {
        width: window.innerWidth,
        contentScroll: content?.scrollWidth || 0,
        contentClient: content?.clientWidth || 0,
        panels: panels.map(node => {
          const r = node.getBoundingClientRect();
          return { left: r.left, right: r.right, visible: r.width > 0 && r.height > 0 };
        }),
      };
    });
    assert(box.contentScroll <= box.contentClient + 1,
      `${label}/${tab} admin content clipped: ${JSON.stringify(box)}`);
    assert(box.panels.length > 0, `${label}/${tab} content missing`);
    for (const panel of box.panels) {
      assert(panel.visible, `${label}/${tab} panel not rendered`);
      assert(panel.left >= -1 && panel.right <= box.width + 1,
        `${label}/${tab} panel clipped: ${JSON.stringify(panel)}`);
    }
    await assertViewport(page, `${label}/${tab}`, [".page h1", ".admin-content"]);
  }

  async function waitForAdminSync(page) {
    for (let attempt = 0; attempt < 20; attempt += 1) {
      const serverRevision = (await apiFetch("/api/state", { token: await getAdminToken() })).json.revision;
      const pageRevision = await page.evaluate(() =>
        typeof remoteRevision === "number" ? remoteRevision : null);
      if (pageRevision === serverRevision) return;
      await wait(350);
    }
    assert.fail("Admin page did not sync to the current server revision before saving");
  }

  async function apiFetch(route, { method = "GET", token, body, headers = {} } = {}) {
    const allHeaders = { ...headers };
    if (body !== undefined) allHeaders["Content-Type"] = "application/json";
    if (token) allHeaders.Authorization = "Bearer " + token;
    const response = await fetch(base + route, {
      method,
      headers: allHeaders,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await response.text();
    let json = null;
    try { json = JSON.parse(text); } catch {}
    return { status: response.status, text, json };
  }

  async function loginApi(username, password, portal) {
    const result = await apiFetch("/api/auth/login", {
      method: "POST", body: { username, password, portal },
    });
    assert.equal(result.status, 200, result.text);
    assert(result.json?.token, "API login token required");
    return result.json.token;
  }

  async function getAdminToken() {
    if (!adminBearer) adminBearer = await loginApi("admin.demo", "DemoAdmin#26", "staff");
    return adminBearer;
  }

  async function getStudentToken() {
    if (!studentBearer) studentBearer = await loginApi("202600001", "DemoStudent#26", "student");
    return studentBearer;
  }

  async function sendCameraEvent(plate, lane, eventId, headers = {}) {
    const camera = lane === "entrance"
      ? { deviceId: "CAM-ENTRANCE", key: keys["CAM-ENTRANCE"] }
      : { deviceId: "CAM-EXIT", key: keys["CAM-EXIT"] };
    assert(camera && camera.key, "Registered camera key required for " + lane);
    const result = await apiFetch("/api/vision/event", {
      method: "POST",
      headers: { "X-Camera-Key": camera.key, ...headers },
      body: {
        type: "PLATE_READ", deviceId: camera.deviceId, eventId,
        observedAt: Date.now(), sourceMode: "live", source: "webcam",
        simulated: false, plate, lane, confidence: 0.97,
      },
    });
    assert.equal(result.status, 200, result.text);
    return result.json;
  }

  async function visitRecords(plate) {
    const token = await getAdminToken();
    const result = await apiFetch("/api/admin/visits?limit=500", { token });
    assert.equal(result.status, 200, result.text);
    return result.json.visits.filter(visit => visit.vehicle_plate === plate);
  }

  async function completeLiveExit(page, plate, eventId) {
    await page.locator('#laneSwitch [data-lane="exit"]').click();
    await page.waitForFunction(
      () => document.querySelector("#laneLabel")?.textContent.trim() === "Exit",
      null, { timeout: 15000 }
    );
    const result = await sendCameraEvent(plate, "exit", eventId);
    assert.equal(result.ok, true, JSON.stringify(result));
    await page.waitForFunction(() => {
      const status = document.querySelector("#crossStatus")?.textContent || "";
      return status.includes("Simulated crossing confirmed") && status.includes("slot released");
    }, null, { timeout: 20000 });
  }

  function runWorker(args) {
    return new Promise((resolve, reject) => {
      const child = spawn(process.env.PYTHON || "python", ["vision_worker.py", ...args], {
        cwd: process.cwd(),
        env: { ...process.env, PYTHONPATH: process.env.PYTHONPATH || "C:\\ppvision" },
      });
      let stdout = "";
      let stderr = "";
      const timer = setTimeout(() => child.kill("SIGKILL"), 90000);
      child.stdout.on("data", chunk => { stdout += chunk.toString(); });
      child.stderr.on("data", chunk => { stderr += chunk.toString(); });
      child.on("error", error => { clearTimeout(timer); reject(error); });
      child.on("close", code => {
        clearTimeout(timer);
        resolve({ code: code === null ? 1 : code, stdout, stderr });
      });
    });
  }

  const server = spawn(process.env.PYTHON || "python", ["server.py", "--host", "127.0.0.1", "--port", String(port), "--db", dbPath], { stdio: "inherit" });
  let browser;
  try {
    let available = false;
    for (let i = 0; i < 90; i++) {
      try { const result = await fetch(base + "/api/health"); if (result.ok) { available = true; break; } } catch {}
      await wait(300);
    }
    assert(available, "Development server failed to start");

    const retired = await fetch(base + "/guard");
    assert.equal(retired.status, 410, "Guard portal must be retired");

    browser = await chromium.launch({ headless: true, args: ["--no-sandbox"] });
    const context = await browser.newContext({ viewport: { width: 1280, height: 850 }, timezoneId: "Asia/Manila" });

    const home = await openPage(context, "home@1280x850");
    await home.goto(base + "/", { waitUntil: "domcontentloaded" });
    assert.equal(await home.locator(".roles .role").count(), 3, "Student, Gate kiosk and Admin choices required");
    assert.deepEqual(await home.locator(".roles .role").evaluateAll(nodes => nodes.map(n => n.getAttribute("href"))), ["/student", "/gate", "/admin"]);
    assert(await home.locator("text=Gate kiosk").count() > 0, "Gate kiosk card required");
    assert.equal(await home.locator('a[href="/guard"]').count(), 0, "No Guard portal link");
    await shot(home, "homepage-audit.png", true);
    await shot(home, "homepage-1280x850.png", true);
    await assertViewport(home, "home@1280x850", [".roles", ".role"]);

    assert.equal(await home.locator('a[href="/flowboard"],a[href="/legacy-board"],a[href="/board"]').count(),0,"No presentation links on homepage");
    for(const route of ["/flowboard","/FlowBoard.html","/StageBoard.html","/stageboard","/board","/legacy-board","/flowboard/"]){
      assert.equal((await fetch(base+route)).status,410,"Retired presentation route "+route);
    }

    const student = await openPage(context, "student@1280x850");
    const admin = await openPage(context, "admin@1280x850");
    async function login(page, route, user, password) {
      await page.goto(base + route, { waitUntil: "domcontentloaded" });
      assert.deepEqual(await page.locator(".hub-nav a").allTextContents(), ["Home"], "Role navigation must only return Home");
      if (route === "/student") {
        await page.locator("#studentUser").fill(user);
        await page.locator("#studentPass").fill(password);
        await page.locator('[data-action="student-sign-in"]').click();
      } else {
        await page.locator("#staffUser").fill(user);
        await page.locator("#staffPass").fill(password);
        await page.locator('[data-action="sign-in"]').click();
      }
    }
    await login(student, "/student", "202600001", "DemoStudent#26");
    await student.locator(".big-number").waitFor({ timeout: 15000 });
    assert.equal((await student.locator(".big-number").innerText()).trim(), "14", "Starting available count");
    assert(await student.locator("#myAssignment .empty").isVisible(), "Student assignment empty state required");
    await shot(student, "student-before-1280x850.png", true);
    await assertViewport(student, "student@1280x850", [".big-number", "#myAssignment"]);

    // V5-03: elapsed-time formatting must call Date.now() and reject bad input.
    const ageChecks = await student.evaluate(() => ({
      invalid: age("not-a-timestamp"),
      missing: age(null),
      future: age(Date.now() + 60000),
      recent: age(Date.now() - 120000),
      hours: age(Date.now() - 3 * 3600000),
      days: age(Date.now() - 2 * 86400000),
    }));
    assert.equal(ageChecks.invalid, "not recorded", "Malformed timestamp must be an honest empty state");
    assert.equal(ageChecks.missing, "not recorded", "Missing timestamp must be an honest empty state");
    assert.equal(ageChecks.future, "just now", "Future timestamp must not be negative");
    assert.equal(ageChecks.recent, "2 min ago", "Recent elapsed time must be accurate");
    assert.equal(ageChecks.hours, "3 hr ago", "Hourly elapsed time must be accurate");
    assert.equal(ageChecks.days, "2 days ago", "Multi-day elapsed time must be accurate");
    await assertNoBadDates(student, "student@1280x850");

    await login(admin, "/admin", "admin.demo", "DemoAdmin#26");
    await admin.locator(".metric strong").first().waitFor({ timeout: 15000 });
    await shot(admin, "admin-overview-1280x850.png", true);
    for (const tab of ADMIN_TABS) {
      await checkAdminTab(admin, tab, "admin@1280x850");
      if (tab === "registry") await shot(admin, "admin-registry-1280x850.png", true);
      if (tab === "flags") await shot(admin, "admin-discrepancies-1280x850.png", true);
    }
    await checkAdminTab(admin, "overview", "admin@1280x850");
    await assertNoBadDates(admin, "admin@1280x850");

    // V5 Admin registry polish: full-width table, no wrapped IDs/plates, no
    // clipped edit inputs, and a compact collapsible add-record form.
    await admin.locator('[data-admin="registry"]').first().click();
    await admin.locator(".registry-table").waitFor({ timeout: 15000 });
    const registryLayout = await admin.evaluate(() => {
      const panel = document.querySelector(".registry-panel");
      const table = document.querySelector(".registry-table");
      const row = table?.querySelector("tbody tr");
      const idCell = row?.querySelector("td.registry-nowrap");
      const plateCell = row?.querySelectorAll("td.registry-nowrap")[4];
      const nameInput = row?.querySelector("input[id^='studentName-']");
      const panelBox = panel?.getBoundingClientRect();
      const inputBox = nameInput?.getBoundingClientRect();
      return {
        panelWidth: panelBox?.width || 0,
        contentWidth: document.querySelector(".admin-content")?.clientWidth || 0,
        tableWidth: table?.getBoundingClientRect().width || 0,
        nowrap: idCell ? getComputedStyle(idCell).whiteSpace : "",
        plateNowrap: plateCell ? getComputedStyle(plateCell).whiteSpace : "",
        inputWidth: inputBox?.width || 0,
        inputRight: inputBox?.right || 0,
        panelRight: panelBox?.right || 0,
      };
    });
    assert(registryLayout.panelWidth >= registryLayout.contentWidth - 2,
      `Registry panel must span the content width: ${JSON.stringify(registryLayout)}`);
    assert(registryLayout.tableWidth >= registryLayout.panelWidth - 40,
      `Registry table must not be compressed: ${JSON.stringify(registryLayout)}`);
    assert.equal(registryLayout.nowrap, "nowrap", "Registry IDs must not wrap");
    assert.equal(registryLayout.plateNowrap, "nowrap", "Registry plates must not wrap");
    assert(registryLayout.inputWidth >= 90 && registryLayout.inputRight <= registryLayout.panelRight + 1,
      `Registry name inputs must not be clipped: ${JSON.stringify(registryLayout)}`);
    assert.equal(await admin.locator("#registryAddForm").isVisible(), true, "Add form must be available");
    await admin.locator('[data-action="toggle-registry-add"]').click();
    assert.equal(await admin.locator("#registryAddForm").isVisible(), false, "Add form must collapse");
    await admin.locator('[data-action="toggle-registry-add"]').click();
    assert.equal(await admin.locator("#registryAddForm").isVisible(), true, "Add form must reopen");
    assert.equal(await admin.locator("#newStudentId").isVisible(), true, "Add form inputs must be reachable");

    // Unsaved Admin input survives section changes, then clears on a real save.
    await admin.locator('[data-admin="registry"]').first().click();
    await admin.locator("#newStudentId").fill("202600011");
    await admin.locator("#newStudentName").fill("Registry Test");
    assert(await admin.locator("#unsavedBadge").isVisible(), "Unsaved badge must appear");
    await admin.locator('[data-admin="overview"]').first().click();
    await admin.locator('[data-admin="registry"]').first().click();
    assert.equal(await admin.locator("#newStudentName").inputValue(), "Registry Test", "Draft must survive tab change");
    assert(await admin.locator("#unsavedBadge").isVisible(), "Draft must remain marked unsaved");

    await admin.locator('[data-admin="verify"]').first().click();
    await admin.locator("#correctSpace").selectOption("S-12");
    await admin.locator("#correctTo").selectOption("occupied");
    await admin.locator("#correctReason").fill("Focus and cancellation check");
    await admin.locator('[data-action="correction-preview"]').click();
    await admin.locator('#dialogRoot [role="dialog"]').waitFor({ timeout: 15000 });
    assert.equal(await admin.locator('#dialogRoot [role="dialog"]').getAttribute("aria-modal"), "true");
    assert.equal(await admin.evaluate(() => document.activeElement?.id), "ackCorrection", "Modal must focus its acknowledgement");
    await admin.keyboard.press("Escape");
    assert.equal(await admin.locator('#dialogRoot [role="dialog"]').count(), 0, "Escape must close modal");
    assert.equal(await admin.evaluate(() => document.activeElement?.dataset.action), "correction-preview", "Modal close must restore focus");

    await admin.locator("#correctSpace").selectOption("S-11");
    await admin.locator("#correctTo").selectOption("occupied");
    await admin.locator("#correctReason").fill("Verified current physical status during regression audit");
    await admin.locator('[data-action="correction-preview"]').click();
    await admin.locator("#ackCorrection").check({ timeout: 5000 });
    await admin.locator('[data-action="correction-approve"]').click();
    assert.equal(await admin.locator('#dialogRoot [role="dialog"]').count(), 0, "Approving must close modal");
    await student.waitForFunction(() => document.querySelector(".big-number")?.textContent.trim() === "13", null, { timeout: 15000 });
    await admin.locator('[data-admin="overview"]').first().click();
    await admin.waitForFunction(() => document.querySelector(".metric strong")?.textContent.trim() === "21 / 34", null, { timeout: 15000 });

    await admin.locator('[data-admin="registry"]').first().click();
    await admin.waitForFunction(() => document.querySelectorAll("#app table tbody tr").length >= 10, null, { timeout: 15000 });
    await admin.locator("#newStudentId").fill("202600011");
    await admin.locator("#newStudentName").fill("Registry Test");
    await admin.locator("#newPlate").fill("TST1234");
    await admin.locator("#newSticker").fill("STK-2026-011");
    await admin.locator("#newStudentPassword").fill("DemoRegistry#26");
    await admin.locator("#newStudentPasswordConfirm").fill("DemoRegistry#26");
    await admin.locator('[data-action="create-student"]').click();
    await admin.waitForFunction(() => [...document.querySelectorAll("#app table tbody tr")].some(row => row.textContent.includes("202600011")), null, { timeout: 15000 });
    assert.equal(await admin.locator("#unsavedBadge").count(), 0, "Saving must clear unsaved state");
    // V12: exercise the actual reset control and verify the resulting credential.
    const editor=admin.locator(".registry-edit").filter({hasText:"Manage record · 202600011"});
    await editor.locator("summary").click();
    await editor.locator("input[id^='reset-']").fill("V12RegistryReset#26");
    await editor.locator("input[id^='confirm-']").fill("V12RegistryReset#26");
    const resetResponse=admin.waitForResponse(r=>r.url().endsWith("/api/admin/students")&&r.request().method()==="POST");
    await editor.locator('[data-action="student-password"]').click();
    assert.equal((await resetResponse).status(),200,"Registry password reset must succeed");
    const resetPage=await context.newPage();
    await login(resetPage,"/student","202600011","V12RegistryReset#26");
    await resetPage.locator(".big-number").waitFor({timeout:15000});
    await resetPage.close();
    await admin.locator('[data-admin="cameras"]').first().click();
    await admin.waitForFunction(() => document.body.innerText.includes("CAM-ENTRANCE"), null, { timeout: 15000 });
    await admin.locator('[data-admin="visits"]').first().click();
    await admin.waitForFunction(() => document.body.innerText.includes("Gate visits"), null, { timeout: 15000 });
    await admin.locator('[data-admin="settings"]').first().click();
    await admin.locator("#autoConfirmParking").waitFor({ timeout: 15000 });
    assert.equal(await admin.locator("#autoReleaseBay").count(), 1, "Auto-release setting required");
    assert.equal(await admin.locator("#requireStickerScan").count(), 1, "Sticker-scan setting required");
    await admin.locator('[data-admin="overview"]').first().click();

    const gate = await openPage(context, "gate@1280x850");
    await gate.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await assertViewport(gate, "gate-standard@1280x850", ["#automationPanel", "#laneSwitch", "#cameraStrip", "#autoPlate", "#barrier", ".standard-prototype-bar"]);
    assert.equal(await gate.locator(".fallback-card").isVisible(), false, "Fallback card stays hidden in default Standard view");
    await openDetailedGate(gate);
    assert.equal(await gate.locator("#plateInput").count(), 1, "Gate plate input required");
    assert.equal(await gate.locator("#crossBtn").isDisabled(), true, "Crossing must be locked before approval");
    assert((await gate.locator(".simulation-banner").innerText()).includes("Simulation only"), "Kiosk must label simulation");
    await reveal(gate, "#autoWorkerNote");
    assert((await gate.locator("#autoWorkerNote").innerText()).includes("optional local preview shows real worker frames"), "Local preview must be described as real worker frames");
    assert(await gate.locator("#automationPanel").isVisible(), "Automation-first panel required");
    assert(await gate.locator(".decision-strip").isVisible(), "Decision strip required");
    await reveal(gate, "#modeSelect");
    assert(await gate.locator("#modeSelect").isVisible(), "Fallback mode selector required");
    await gate.locator("#demoPlateList .plate-chip").first().waitFor({ timeout: 15000 });
    assert((await gate.locator("#demoPlateList .plate-chip").count()) >= 10, "Seeded demo plates must load");
    await shot(gate, "gate-awaiting-1280x850.png", true);
    await assertViewport(gate, "gate@1280x850", ["#automationPanel", ".decision-strip", "#laneSwitch", "#workflow", "#plateInput"]);
    assert.equal(await gate.locator("#autoPhase").innerText(), "Awaiting plate read", "Automation must start awaiting evidence");

    await gate.locator("#plateInput").fill("ZZZ9999");
    await gate.locator("#authorizeBtn").click();
    await gate.locator("#result.denied").waitFor({ timeout: 15000 });
    assert.equal(await gate.locator("#crossBtn").isDisabled(), true, "Denied vehicle must not open barrier");
    assert(!(await gate.locator("#result").innerText()).includes("Assigned slot"), "Denied vehicle must get no slot");
    await gate.waitForFunction(() => document.querySelector("#autoDecision")?.textContent.includes("DENIED"), null, { timeout: 15000 });
    assert.equal(await gate.locator("#latestPlate").innerText(), "ZZZ9999", "Latest plate must be displayed");
    assert((await gate.locator("#latestReason").innerText()).length > 0, "Denial reason must be displayed");
    assert.equal(await gate.locator("#stepDecision").getAttribute("data-step-state"), "blocked", "Denial must block workflow");
    await shot(gate, "gate-denied-1280x850.png", true);
    await gate.locator("#resetBtn").click();

    await gate.locator("#plateInput").fill("ABC1234");
    await gate.locator("#authorizeBtn").click();
    await gate.locator("#result.ok").waitFor({ timeout: 15000 });
    assert((await gate.locator("#result").innerText()).includes("Assigned slot"), "Approval must assign a slot");
    assert.equal(await gate.locator("#crossBtn").isDisabled(), true, "Approval alone must not permit crossing");
    await gate.waitForFunction(() => !document.querySelector("#ackBtn")?.disabled, null, { timeout: 15000 });
    await gate.locator("#ackBtn").click();
    await gate.waitForFunction(() => !document.querySelector("#crossBtn")?.disabled, null, { timeout: 15000 });
    await gate.locator("#crossBtn").click();
    await gate.waitForFunction(() => document.querySelector("#crossStatus")?.textContent.includes("Simulated crossing confirmed"), null, { timeout: 15000 });
    await gate.waitForFunction(() => document.querySelector("#barrierState")?.textContent.toLowerCase() === "closed", null, { timeout: 15000 });
    await student.waitForFunction(() => document.querySelector(".big-number")?.textContent.trim() === "12", null, { timeout: 15000 });

    await gate.locator('#laneSwitch [data-lane="exit"]').click();
    await gate.locator("#plateInput").fill("ABC1234");
    await gate.locator("#authorizeBtn").click();
    await gate.locator("#result.ok").waitFor({ timeout: 15000 });
    await gate.waitForFunction(() => !document.querySelector("#ackBtn")?.disabled, null, { timeout: 15000 });
    await gate.locator("#ackBtn").click();
    await gate.waitForFunction(() => !document.querySelector("#crossBtn")?.disabled, null, { timeout: 15000 });
    await gate.locator("#crossBtn").click();
    await gate.waitForFunction(() => document.querySelector("#crossStatus")?.textContent.includes("slot released"), null, { timeout: 15000 });
    await student.waitForFunction(() => document.querySelector(".big-number")?.textContent.trim() === "13", null, { timeout: 15000 });
    await shot(gate, "gate-audit.png");
    // Only one kiosk page should own live-camera automation during the proofs
    // below; otherwise several polling pages race to acknowledge/cross.
    await gate.close();


    // V6: deterministic mocked local-webcam kiosk. The preview body is a real
    // decoded 1x1 PNG in a valid multipart frame; status, measurements and
    // errors are supplied only by the mocked worker status endpoint.
    const PNG_1X1_CAMERA = Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGM4IaD3HwAEsAIGhDB3/gAAAABJRU5ErkJggg==",
      "base64"
    );
    const previewPath = "/api/gate/camera/preview.mjpg";
    const previewBoundary = "parkpulseCameraBoundary";
    const previewFrame = Buffer.concat([
      Buffer.from(`--${previewBoundary}\r\nContent-Type: image/png\r\n\r\n`),
      PNG_1X1_CAMERA,
      Buffer.from(`\r\n--${previewBoundary}--\r\n`),
    ]);
    const emptyGateState = () => ({
      lane: "entrance", barrier: "closed", pending: [], lastCommand: null,
      visit: null, simulated: true, canAck: false, canCross: false,
      stateVersion: 1, authorization: null, authorizationHistory: [],
    });
    const cameraDeviceList = {
      ok: true, devices: [{ id: "webcam:0", index: 0, label: "Default webcam (index 0)" }],
    };

    const cameraUi = await openPage(context, "gate-camera-ui@1280x850");
    const cameraStarts = [];
    const cameraStops = [];
    const previewRequests = [];
    const phaseSequence = [
      "opening_camera", "loading_models", "ready", "scanning",
      "processing", "plate_recognized", "access_granted",
    ];
    let cameraRunning = false;
    let cameraLane = "entrance";
    let cameraStartedAt = 0;
    await cameraUi.route("**/api/gate/state*", route => route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify(emptyGateState()),
    }));
    await cameraUi.route("**/api/gate/camera/devices*", route => route.fulfill({
      status: 200, contentType: "application/json", body: JSON.stringify(cameraDeviceList),
    }));
    await cameraUi.route("**/api/gate/camera/status*", route => {
      const index = cameraRunning
        ? Math.min(phaseSequence.length - 1, Math.floor((Date.now() - cameraStartedAt) / 950))
        : -1;
      const phase = index >= 0 ? phaseSequence[index] : "stopped";
      const hasPlate = phase === "access_granted";
      const now = Date.now();
      route.fulfill({
        status: 200, contentType: "application/json",
        body: JSON.stringify({
          ok: true, running: cameraRunning, state: phase, mode: cameraLane,
          deviceId: "webcam:0", source: "webcam:0", lane: cameraLane, phase,
          detail: "Mocked local worker telemetry",
          recognizedPlate: hasPlate ? "CAM1234" : null,
          confidence: hasPlate ? 0.97 : null,
          bay: hasPlate ? "S-12" : null, zone: hasPlate ? "Lower A" : null,
          decision: hasPlate ? "approved" : null, reason: hasPlate ? "AUTHORIZED" : null,
          captureFps: 14.8, ocrLatencyMs: 240, framesCaptured: 12, ocrRuns: 3,
          lastFrameAt: cameraRunning ? now : null,
          streamUrl: cameraRunning ? base + previewPath + "?token=mock-preview-token" : null,
          streamToken: cameraRunning ? "mock-preview-token" : null,
          paperRoi: [0.08, 0.12, 0.92, 0.88],
          error: null, pid: 4242, startedAt: cameraStartedAt || null, updatedAt: now,
          devices: cameraDeviceList.devices,
        }),
      });
    });
    await cameraUi.route("**/api/gate/camera/start", route => {
      const body = JSON.parse(route.request().postData() || "{}");
      cameraStarts.push(body);
      cameraRunning = true;
      cameraLane = body.mode;
      cameraStartedAt = Date.now();
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ok: true }) });
    });
    await cameraUi.route("**/api/gate/camera/stop", route => {
      cameraStops.push(JSON.parse(route.request().postData() || "{}"));
      cameraRunning = false;
      cameraStartedAt = 0;
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ok: true }) });
    });
    await cameraUi.route("**/api/gate/camera/preview.mjpg*", route => {
      previewRequests.push(route.request().url());
      route.fulfill({
        status: 200,
        contentType: `multipart/x-mixed-replace; boundary=${previewBoundary}`,
        body: previewFrame,
      });
    });

    await cameraUi.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await openDetailedGate(cameraUi);
    await cameraUi.locator("#cameraStrip").waitFor({ timeout: 15000 });
    assert.deepEqual(
      await cameraUi.locator("#cameraDevice option").evaluateAll(options => options.map(option => [option.value, option.textContent.trim()])),
      [["webcam:0", "Default webcam (index 0)"]],
      "Device options must come from the camera devices endpoint"
    );
    assert.equal(await cameraUi.locator("#cameraPreview").isVisible(), false, "Preview must be hidden when idle");
    assert.equal(await cameraUi.locator("#cameraPreview").getAttribute("src"), null, "No preview src when idle");
    assert.equal(await cameraUi.locator("#cameraStreamState").innerText(), "Offline", "Idle stream state");
    assert.equal(await cameraUi.locator("#cameraPhase").innerText(), "Camera stopped", "Idle phase label");
    assert.equal(await cameraUi.locator("#cameraPreviewEmpty").isVisible(), true, "Idle preview text required");
    assert.equal(await cameraUi.locator("#cameraStartBtn").isDisabled(), false);
    assert.equal(await cameraUi.locator("#cameraStopBtn").isDisabled(), true);
    await cameraUi.evaluate(() => {
      window.__cameraPhases = [];
      const node = document.getElementById("cameraPhase");
      new MutationObserver(() => window.__cameraPhases.push(node.textContent.trim()))
        .observe(node, { childList: true, subtree: true, characterData: true });
    });

    await cameraUi.locator("#cameraStartBtn").click();
    await cameraUi.waitForFunction(() => {
      const img = document.getElementById("cameraPreview");
      return img && !img.hidden && img.complete && img.naturalWidth > 0;
    }, null, { timeout: 15000 });
    await cameraUi.waitForFunction(
      () => document.querySelector("#cameraPhase")?.textContent.trim() === "Access granted",
      null, { timeout: 20000 }
    );
    const roiBox = await cameraUi.evaluate(() => {
      const roi = document.getElementById("cameraRoi");
      const frame = document.getElementById("cameraPreviewFrame");
      if (!roi || !frame) return null;
      const r = roi.getBoundingClientRect();
      const f = frame.getBoundingClientRect();
      return { hidden: roi.hidden, w: r.width, h: r.height, fw: f.width, fh: f.height };
    });
    assert(roiBox && roiBox.hidden === false && roiBox.w > 80 && roiBox.h > 40, "OCR ROI guide must be visible: " + JSON.stringify(roiBox));
    assert.equal(cameraStarts.length, 1, "Start must be posted once");
    assert.deepEqual(cameraStarts[0], { mode: "entrance", source: "webcam:0", deviceIndex: 0 }, "Start body must carry lane/source/index only");
    assert(previewRequests.some(url => url === base + previewPath + "?token=mock-preview-token"), "Preview must use the server-issued stream URL");
    assert.equal(await cameraUi.locator("#cameraPreview").getAttribute("src"), base + previewPath + "?token=mock-preview-token");
    const observedPhases = await cameraUi.evaluate(() => window.__cameraPhases || []);
    for (const label of [
      "Opening camera", "Loading recognition models", "Ready — show license plate",
      "Scanning plate", "Processing recognition", "Plate recognized", "Access granted",
    ]) {
      assert(observedPhases.includes(label), `Worker phase ${label} must be observed: ${JSON.stringify(observedPhases)}`);
    }
    assert.equal(await cameraUi.locator("#cameraPlate").innerText(), "CAM1234", "Supplementary plate must be shown");
    assert.equal(await cameraUi.locator("#cameraConfidence").innerText(), "97%", "Measured confidence must be shown");
    assert.equal(await cameraUi.locator("#cameraResult").innerText(), "approved · AUTHORIZED", "Supplementary result must be shown");
    assert.equal(await cameraUi.locator("#cameraBay").innerText(), "S-12", "Supplementary bay must be shown");
    assert.equal(await cameraUi.locator("#cameraZone").innerText(), "Lower A", "Supplementary zone must be shown");
    assert.equal(await cameraUi.locator("#autoPlate").innerText(), "—", "Camera readout must not drive the authoritative plate");
    assert(!(await cameraUi.locator("#result").innerText()).includes("CAM1234"), "Camera readout must not authorize a fallback result");
    await reveal(cameraUi, "#cameraDetails");
    const cameraDiag = await cameraUi.evaluate(() => Object.fromEntries(
      ["cameraWorkerState", "cameraDeviceLabel", "cameraStreamUrl", "cameraLastFrame",
        "cameraFrames", "cameraCaptureFps", "cameraOcrLatency", "cameraOcrRuns",
        "cameraCommand", "cameraLog", "cameraErrorDetail", "cameraDiagnostics"]
        .map(id => [id, document.getElementById(id)?.textContent.trim() || ""])
    ));
    assert.equal(cameraDiag.cameraWorkerState, "access_granted");
    assert.equal(cameraDiag.cameraDeviceLabel, "webcam:0");
    assert(cameraDiag.cameraStreamUrl.includes(previewPath) && cameraDiag.cameraStreamUrl.includes("[redacted]"), "Diagnostics must redact the preview token: " + cameraDiag.cameraStreamUrl);
    assert.notEqual(cameraDiag.cameraLastFrame, "—", "Last frame time must be server-reported");
    assert.equal(cameraDiag.cameraFrames, "12");
    assert.equal(cameraDiag.cameraCaptureFps, "14.8");
    assert.equal(cameraDiag.cameraOcrLatency, "240 ms");
    assert.equal(cameraDiag.cameraOcrRuns, "3");
    assert.equal(cameraDiag.cameraCommand, "approved · AUTHORIZED");
    assert.equal(cameraDiag.cameraLog, "Mocked local worker telemetry");
    assert.equal(cameraDiag.cameraErrorDetail, "—");
    assert(cameraDiag.cameraDiagnostics.includes("measured by the worker"), "Diagnostics must attribute measurements to the worker");
    const cameraDomText = await cameraUi.evaluate(() => document.documentElement.outerHTML);
    assert(!cameraDomText.includes(keys["CAM-ENTRANCE"]), "No camera key in the gate DOM");
    assert(!cameraDomText.includes("api_key_hash"), "No camera hash in the gate DOM");
    assert(!cameraDomText.includes("UAT-SECRET-MARKER"), "No plaintext camera secret in the gate DOM");
    assert(!JSON.stringify(cameraStarts).includes(keys["CAM-ENTRANCE"]), "No camera key in camera POST bodies");
    await shot(cameraUi, "gate-camera-ui-1280x850.png", true);

    // Lane switching restarts the managed worker on the new mode and must not
    // carry entrance OCR/authorization into the exit readout.
    await cameraUi.locator("#cameraLaneSelect").selectOption("exit");
    for (let attempt = 0; attempt < 60 && cameraStarts.length < 2; attempt += 1) await wait(50);
    assert.equal(cameraStarts.length, 2, "Lane switch must restart the camera once");
    assert.deepEqual(cameraStarts[1], { mode: "exit", source: "webcam:0", deviceIndex: 0 }, "Restart must use the exit lane");
    assert.equal(await cameraUi.locator("#laneLabel").innerText(), "Exit", "Authoritative lane label must follow the camera lane select");
    await cameraUi.waitForFunction(() => document.querySelector("#cameraLane")?.textContent.trim() === "Exit", null, { timeout: 5000 });
    assert.equal(await cameraUi.locator("#cameraLane").innerText(), "Exit", "Camera lane mirror must follow the select");
    await cameraUi.waitForFunction(() =>
      document.querySelector("#cameraPlate")?.textContent.trim() === "—" &&
      document.querySelector("#cameraResult")?.textContent.trim() === "—" &&
      document.querySelector("#cameraBay")?.textContent.trim() === "—" &&
      document.querySelector("#cameraZone")?.textContent.trim() === "—",
      null, { timeout: 5000 }
    );
    await cameraUi.waitForFunction(() =>
      document.querySelector('#laneSwitch [data-lane="exit"]')?.getAttribute("aria-pressed") === "true",
      null, { timeout: 5000 }
    );

    await cameraUi.locator("#cameraStopBtn").click();
    await cameraUi.waitForFunction(
      () => document.querySelector("#cameraStreamState")?.textContent.trim() === "Offline",
      null, { timeout: 5000 }
    );
    assert.equal(cameraStops.length, 1, "Stop must be posted exactly once");
    assert.equal(await cameraUi.locator("#cameraStartBtn").isDisabled(), false, "Start button must reset after stop");
    assert.equal(await cameraUi.locator("#cameraStopBtn").isDisabled(), true, "Stop button must reset after stop");
    assert.equal(await cameraUi.locator("#cameraPreview").getAttribute("src"), null, "Stop must clear preview src");
    assert.equal(await cameraUi.locator("#cameraPreview").isVisible(), false, "Stop must hide preview");
    await cameraUi.close();

    // Stale frames and worker errors must disconnect the preview without ever
    // authorizing, crossing or duplicating a visit.
    const camDisconnected = await openPage(context, "gate-camera-disconnected@1280x850");
    const dropError = "worker frame stale: no frame for 20s";
    let dropAuthorizes = 0;
    let dropCrosses = 0;
    await camDisconnected.route("**/api/gate/state*", route => route.fulfill({
      status: 200, contentType: "application/json", body: JSON.stringify(emptyGateState()),
    }));
    await camDisconnected.route("**/api/gate/camera/devices*", route => route.fulfill({
      status: 200, contentType: "application/json", body: JSON.stringify(cameraDeviceList),
    }));
    await camDisconnected.route("**/api/gate/camera/status*", route => route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({
        ok: true, running: true, state: "recognition_error", mode: "entrance",
        deviceId: "webcam:0", source: "webcam:0", lane: "entrance", phase: "recognition_error",
        detail: "Local worker reported a stale frame", recognizedPlate: "STALE123",
        confidence: 0.9, bay: "S-99", zone: "Lower A", decision: "approved", reason: "AUTHORIZED",
        captureFps: 0, ocrLatencyMs: null, framesCaptured: 4, ocrRuns: 1,
        lastFrameAt: Date.now() - 20000,
        streamUrl: base + previewPath + "?token=drop-token", streamToken: "drop-token",
        error: dropError, pid: 4242, startedAt: Date.now() - 20000, updatedAt: Date.now(),
        devices: cameraDeviceList.devices,
      }),
    }));
    await camDisconnected.route("**/api/gate/camera/preview.mjpg*", route => route.fulfill({
      status: 200, contentType: "text/plain", body: "no frame",
    }));
    await camDisconnected.route("**/api/gate/authorize", route => {
      dropAuthorizes += 1;
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ok: false, denied: true, reason: "must not run" }) });
    });
    await camDisconnected.route("**/api/gate/cross", route => {
      dropCrosses += 1;
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ok: false, reason: "must not run" }) });
    });
    await camDisconnected.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await camDisconnected.waitForFunction(
      () => document.querySelector("#cameraStreamState")?.textContent.trim() === "Disconnected",
      null, { timeout: 10000 }
    );
    await camDisconnected.locator("#cameraPreview").dispatchEvent("error");
    assert.equal(await camDisconnected.locator("#cameraError").innerText(), dropError, "Exact worker error must be shown");
    assert.equal(await camDisconnected.locator("#cameraPhase").innerText(), "Recognition error", "Worker error phase must be honest");
    assert.equal(await camDisconnected.locator("#cameraPreview").isVisible(), false, "Disconnect must hide preview");
    assert.equal(await camDisconnected.locator("#cameraPreviewEmpty").isVisible(), true, "Disconnect must show empty preview text");
    assert.equal(dropAuthorizes, 0, "Disconnect must not authorize");
    assert.equal(dropCrosses, 0, "Disconnect must not cross");
    assert.equal((await visitRecords("STALE123")).length, 0, "Disconnect must not duplicate a visit");
    await shot(camDisconnected, "gate-camera-disconnected-1280x850.png", true);
    await camDisconnected.close();

    // V7: first preview request fails with HTTP 503, then subsequent requests
    // return valid frames under the same session token. The preview must
    // reconnect without a worker restart.
    const camReconnect = await openPage(context, "gate-camera-reconnect@1280x850");
    let reconnectPreviewRequests = 0;
    let reconnectStarts = 0;
    let reconnectRunning = false;
    let reconnectStartedAt = 0;
    await camReconnect.route("**/api/gate/state*", route => route.fulfill({
      status: 200, contentType: "application/json", body: JSON.stringify(emptyGateState()),
    }));
    await camReconnect.route("**/api/gate/camera/devices*", route => route.fulfill({
      status: 200, contentType: "application/json", body: JSON.stringify(cameraDeviceList),
    }));
    await camReconnect.route("**/api/gate/camera/status*", route => route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({
        ok: true, running: reconnectRunning, state: reconnectRunning ? "scanning" : "stopped",
        mode: "entrance", deviceId: "webcam:0", source: "webcam:0", lane: "entrance",
        phase: reconnectRunning ? "scanning" : "stopped", detail: "Reconnect test",
        recognizedPlate: null, confidence: null, bay: null, zone: null, decision: null, reason: null,
        captureFps: 15, ocrLatencyMs: 120, framesCaptured: reconnectRunning ? 10 : 0, ocrRuns: reconnectRunning ? 2 : 0,
        lastFrameAt: reconnectRunning ? Date.now() : null,
        streamUrl: reconnectRunning ? base + previewPath + "?token=reconnect-token" : null,
        streamToken: reconnectRunning ? "reconnect-token" : null,
        paperRoi: [0.08, 0.12, 0.92, 0.88],
        error: null, pid: 5151, startedAt: reconnectStartedAt || null, updatedAt: Date.now(),
        devices: cameraDeviceList.devices,
      }),
    }));
    await camReconnect.route("**/api/gate/camera/start", route => {
      reconnectStarts += 1;
      reconnectRunning = true;
      reconnectStartedAt = Date.now();
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ok: true }) });
    });
    await camReconnect.route("**/api/gate/camera/stop", route => {
      reconnectRunning = false;
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ok: true }) });
    });
    await camReconnect.route("**/api/gate/camera/preview.mjpg*", async route => {
      reconnectPreviewRequests += 1;
      if (reconnectPreviewRequests === 1) {
        return route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ ok: false, error: "No fresh camera frame is available" }) });
      }
      // Span multiple status polls: a pending same-session request must survive.
      await wait(1800);
      return route.fulfill({
        status: 200,
        contentType: `multipart/x-mixed-replace; boundary=${previewBoundary}`,
        body: previewFrame,
      });
    });
    await camReconnect.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await camReconnect.locator("#cameraStartBtn").click();
    await camReconnect.waitForFunction(() => {
      const img = document.getElementById("cameraPreview");
      return img && !img.hidden && img.complete && img.naturalWidth > 0;
    }, null, { timeout: 15000 });
    assert.equal(reconnectStarts, 1, "Preview recovery must not restart the worker");
    assert.equal(reconnectPreviewRequests, 2, "Retry once after 503; polling must not abort an in-progress preview");
    assert.equal(await camReconnect.locator("#cameraStreamState").innerText(), "Connected");
    await camReconnect.close();

    // V5-04: a later, unrelated denial must not replace the actionable
    // approval's plate, decision, bay, zone or workflow. It stays separate in
    // the secondary observation section.
    const mixedNow = Date.now();
    const mixed = await openPage(context, "gate-mixed-decisions@1280x850");
    await mixed.route("**/api/gate/state*", route => route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({
        lane: "entrance", barrier: "closed", pending: [], lastCommand: null,
        visit: {
          id: "MIXED-VISIT", plate: "ABC1234", bay: "S-11", zone: "Lower A",
          status: "active", parkedAt: mixedNow - 1000,
        },
        simulated: true, canAck: false, canCross: false, stateVersion: 42,
        actionableAuthorization: {
          id: "MIXED-APPROVED", decision: "approved", status: "acknowledged",
          reason: "AUTHORIZED", display: "ABC1234", plate: "ABC1234",
          sourceMode: "live", source: "webcam", evidenceType: "live_ocr",
          visitId: "MIXED-VISIT", commandId: "MIXED-CMD", bay: "S-11",
          issuedAt: mixedNow - 5000, student: null,
        },
        authorization: {
          id: "MIXED-APPROVED", decision: "approved", status: "acknowledged",
          reason: "AUTHORIZED", display: "ABC1234", plate: "ABC1234",
          sourceMode: "live", source: "webcam", evidenceType: "live_ocr",
          visitId: "MIXED-VISIT", commandId: "MIXED-CMD", bay: "S-11",
          issuedAt: mixedNow - 5000, student: null,
        },
        lastPlateDecision: {
          id: "MIXED-DENIED", decision: "denied", status: "pending",
          reason: "UNREGISTERED_PLATE", display: "ZZZ9999", plate: "ZZZ9999",
          sourceMode: "live", source: "webcam", evidenceType: "live_ocr",
          visitId: null, commandId: null, bay: null, issuedAt: mixedNow,
        },
        authorizationHistory: [{
          id: "MIXED-DENIED", decision: "denied", status: "pending",
          plate: "ZZZ9999", reason: "UNREGISTERED_PLATE", sourceMode: "live",
        }],
      }),
    }));
    await mixed.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await mixed.waitForFunction(
      () => document.querySelector("#autoPlate")?.textContent.trim() === "ABC1234",
      null, { timeout: 15000 }
    );
    const mixedPrimary = await mixed.evaluate(() => Object.fromEntries(
      ["autoPlate", "autoDecision", "autoBay", "autoZone", "latestPlate",
        "latestDecision", "latestReason", "assignmentBay", "assignmentZone",
        "autoPhase"].map(id => [id, document.getElementById(id)?.textContent.trim() || ""])
      ));
    assert.equal(mixedPrimary.autoPlate, "ABC1234", "Actionable plate must follow the approval");
    assert.match(mixedPrimary.autoDecision, /APPROVED/, "Actionable decision must follow the approval");
    assert.equal(mixedPrimary.autoBay, "S-11", "Actionable bay must follow the approval");
    assert.equal(mixedPrimary.assignmentBay, "S-11", "Decision strip bay must follow the approval");
    assert.equal(mixedPrimary.latestPlate, "ABC1234", "Latest current plate must not be an unrelated denial");
    assert.match(mixedPrimary.latestDecision, /APPROVED/, "Current decision must not be an unrelated denial");
    assert.match(mixedPrimary.latestReason, /AUTHORIZED/, "Current reason must not be an unrelated denial");
    for (const [id, value] of Object.entries(mixedPrimary)) {
      assert(!value.includes("ZZZ9999"), `${id} mixed in the unrelated denied plate`);
      assert(!value.includes("UNREGISTERED"), `${id} mixed in the unrelated denial reason`);
    }
    await reveal(mixed, "#latestObservationPlate");
    assert.equal(await mixed.locator("#latestObservationPlate").innerText(), "ZZZ9999", "Unrelated plate must remain separately visible");
    assert.match(await mixed.locator("#latestObservationDecision").innerText(), /DENIED/, "Unrelated decision must remain separately visible");
    assert.match(await mixed.locator("#latestObservationReason").innerText(), /UNREGISTERED/, "Unrelated reason must remain separately visible");
    assert.equal(await mixed.locator("#stepDecision").getAttribute("data-step-state"), "done", "Unrelated denial must not block the approved workflow");
    assert.equal(await mixed.locator("#stepCrossing").getAttribute("data-step-state"), "active", "Approved workflow must await its simulated crossing");
    await assertNoBadDates(mixed, "gate-mixed-decisions@1280x850");
    await shot(mixed, "gate-mixed-decisions-1280x850.png", true);
    await mixed.close();

    // Authenticated live camera events must drive the full simulated lifecycle
    // on an already-open kiosk: no manual plate entry and no second approval.
    const liveRun = Date.now();
    const live = await openPage(context, "gate-live@1280x850");
    await live.addInitScript(() => {
      window.v9Spoken = [];
      Object.defineProperty(window, "speechSynthesis", { configurable: true, value: {
        cancel(){}, speak(utterance){ window.v9Spoken.push(utterance.text); }
      }});
      window.SpeechSynthesisUtterance = class { constructor(text){this.text=text;} };
    });
    await live.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await openDetailedGate(live);
    await live.locator("#ackBtn").waitFor({ timeout: 15000 });
    const entryStart = Date.now();
    const entryEvent = await sendCameraEvent(
      "DEF5678", "entrance", "browser-live-entry-" + liveRun
    );
    assert.equal(entryEvent.ok, true, JSON.stringify(entryEvent));
    await live.waitForFunction(() => {
      const status = document.querySelector("#crossStatus")?.textContent || "";
      const result = document.querySelector("#result")?.textContent || "";
      return status.includes("Simulated crossing confirmed") &&
        status.includes("Recognition evidence remains live OCR") &&
        result.includes("DEF5678");
    }, null, { timeout: 20000 });
    assert(Date.now() - entryStart >= 4900, "V9 live crossing must wait five seconds");
    const spokenEntry = await live.evaluate(() => window.v9Spoken.filter(x => x.includes("Please proceed to parking slot")));
    assert.equal(spokenEntry.length, 1, "Entry announcement should be spoken exactly once");
    assert.match(spokenEntry[0], /S \d{2}/, "Entry announcement must include the assigned slot");
    assert((await live.locator("#result").innerText()).includes("Assigned slot"),
      "Live authorization must auto-assign a parking bay");
    assert.equal(await live.locator("#autoCamera").innerText(), "webcam", "Camera/source must show the live source");
    assert.match(await live.locator("#autoDetection").innerText(), /live_ocr/i, "Detection evidence must be live OCR");
    assert.equal(await live.locator("#autoPlate").innerText(), "DEF5678", "Latest plate must follow the live read");
    assert.match(await live.locator("#autoDecision").innerText(), /APPROVED/, "Authorization must be visible");
    assert((await live.locator("#autoReason").innerText()).length > 0, "Authorization reason must be visible");
    assert.match(await live.locator("#autoBay").innerText(), /^S-\d{2}$/, "Assigned bay must be visible");
    assert((await live.locator("#autoZone").innerText()).length > 0, "Assigned zone must be visible");
    assert((await live.locator("#autoWorker").innerText()).includes("Live OCR decision recorded at"), "Worker status must be inferred from the live decision");
    for (const id of ["stepPlate", "stepDecision", "stepBarrier", "stepCrossing", "stepRecord"]) {
      assert.equal(await live.locator("#" + id).getAttribute("data-step-state"), "done", `${id} must complete`);
    }
    await shot(live, "gate-approved-1280x850.png", true);
    await live.waitForFunction(
      () => document.querySelector("#barrierState")?.textContent.toLowerCase() === "closed",
      null, { timeout: 15000 }
    );
    await student.waitForFunction(
      () => document.querySelector(".big-number")?.textContent.trim() === "12",
      null, { timeout: 15000 }
    );
    await admin.waitForFunction(
      () => document.querySelector(".metric strong")?.textContent.trim() === "22 / 34",
      null, { timeout: 15000 }
    );

    await live.locator('#laneSwitch [data-lane="exit"]').click();
    await live.waitForFunction(
      () => document.querySelector("#laneLabel")?.textContent.trim() === "Exit",
      null, { timeout: 15000 }
    );
    const exitEvent = await sendCameraEvent(
      "DEF5678", "exit", "browser-live-exit-" + liveRun
    );
    assert.equal(exitEvent.ok, true, JSON.stringify(exitEvent));
    await live.waitForFunction(() => window.v9Spoken.some(x => x.includes("Have a safe trip")), null, { timeout: 4000 });
    assert(!(await live.locator("#crossStatus").innerText()).includes("Simulated crossing confirmed"), "Exit voice must start before crossing completes");
    await live.waitForFunction(() => {
      const status = document.querySelector("#crossStatus")?.textContent || "";
      const result = document.querySelector("#result")?.textContent || "";
      return status.includes("Simulated crossing confirmed") &&
        status.includes("slot released") && result.includes("DEF5678");
    }, null, { timeout: 20000 });
    await student.waitForFunction(
      () => document.querySelector(".big-number")?.textContent.trim() === "13",
      null, { timeout: 15000 }
    );
    await admin.waitForFunction(
      () => document.querySelector(".metric strong")?.textContent.trim() === "21 / 34",
      null, { timeout: 15000 }
    );
    await shot(live, "gate-live-audit.png");
    await live.close();

    // V3-04: a lost acknowledgement response must retry, then continue to the
    // simulated crossing without creating a second visit or movement.
    const ackRecovery = await openPage(context, "gate-ack-recovery@1280x850");
    await ackRecovery.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await ackRecovery.locator("#ackBtn").waitFor({ timeout: 15000 });
    let ackAttempts = 0;
    let ackCrossAttempts = 0;
    const ackCrossIds = [];
    await ackRecovery.route("**/api/gate/ack", route => {
      ackAttempts += 1;
      if (ackAttempts === 1) return route.fulfill({
        status: 500, contentType: "application/json",
        body: JSON.stringify({ error: "transient acknowledgement failure" })
      });
      return route.continue();
    });
    await ackRecovery.route("**/api/gate/cross", route => {
      ackCrossAttempts += 1;
      ackCrossIds.push(JSON.parse(route.request().postData() || "{}").requestId);
      return route.continue();
    });
    let recoveryResult = await sendCameraEvent(
      "GHI9012", "entrance", "browser-v3-ack-" + liveRun
    );
    assert.equal(recoveryResult.ok, true, JSON.stringify(recoveryResult));
    await ackRecovery.waitForFunction(() => {
      const status = document.querySelector("#crossStatus")?.textContent || "";
      return status.includes("Simulated crossing confirmed") && status.includes("auto-parked");
    }, null, { timeout: 20000 });
    assert.equal(ackAttempts, 2, "transient ack must be retried once");
    assert.equal(ackCrossAttempts, 1, "ack retry must not duplicate the crossing");
    assert.equal(new Set(ackCrossIds).size, 1);
    let records = await visitRecords("GHI9012");
    assert.equal(records.length, 1, "ack recovery must create exactly one visit");
    assert.equal(records[0].status, "active");
    await completeLiveExit(ackRecovery, "GHI9012", "browser-v3-ack-exit-" + liveRun);
    records = await visitRecords("GHI9012");
    assert.equal(records.length, 1, "exit must not create another visit");
    assert.equal(records[0].status, "closed");
    await ackRecovery.close();

    // V3-04: a lost crossing response must retry with the same request ID and
    // must not confirm a second entry.
    const crossRecovery = await openPage(context, "gate-cross-recovery@1280x850");
    await crossRecovery.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await crossRecovery.locator("#ackBtn").waitFor({ timeout: 15000 });
    let crossAckAttempts = 0;
    let crossAttempts = 0;
    const crossIds = [];
    await crossRecovery.route("**/api/gate/ack", route => {
      crossAckAttempts += 1;
      return route.continue();
    });
    await crossRecovery.route("**/api/gate/cross", route => {
      crossAttempts += 1;
      crossIds.push(JSON.parse(route.request().postData() || "{}").requestId);
      if (crossAttempts === 1) return route.fulfill({
        status: 500, contentType: "application/json",
        body: JSON.stringify({ error: "transient crossing failure" })
      });
      return route.continue();
    });
    recoveryResult = await sendCameraEvent(
      "JKL3456", "entrance", "browser-v3-cross-" + liveRun
    );
    assert.equal(recoveryResult.ok, true, JSON.stringify(recoveryResult));
    await crossRecovery.waitForFunction(() => {
      const status = document.querySelector("#crossStatus")?.textContent || "";
      return status.includes("Simulated crossing confirmed") && status.includes("auto-parked");
    }, null, { timeout: 20000 });
    assert.equal(crossAckAttempts, 1);
    assert.equal(crossAttempts, 2, "transient crossing must be retried once");
    assert.equal(new Set(crossIds).size, 1, "crossing retry must keep stable identity");
    records = await visitRecords("JKL3456");
    assert.equal(records.length, 1, "crossing recovery must create exactly one visit");
    assert.equal(records[0].status, "active");
    await completeLiveExit(crossRecovery, "JKL3456", "browser-v3-cross-exit-" + liveRun);
    records = await visitRecords("JKL3456");
    assert.equal(records.length, 1);
    assert.equal(records[0].status, "closed");
    await crossRecovery.close();

    // V3-04: a delayed entrance-state response must not overwrite the kiosk
    // after the operator has switched to the exit lane.
    const stale = await openPage(context, "gate-stale-state@1280x850");
    let delayedState = null;
    await stale.route("**/api/gate/state?lane=entrance", route => {
      if (!delayedState) { delayedState = route; return; }
      return route.continue();
    });
    await stale.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await stale.locator("#ackBtn").waitFor({ timeout: 15000 });
    await wait(200);
    await stale.locator('#laneSwitch [data-lane="exit"]').click();
    await wait(1800);
    assert(delayedState, "An entrance state request must be held for the stale test");
    await delayedState.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({
        lane: "entrance", barrier: "raised", pending: [], lastCommand: null,
        visit: null, simulated: true, canAck: true, canCross: false,
        stateVersion: 99,
        authorization: {
          id: "STALE-AUTH", decision: "approved", status: "pending",
          reason: "STALE", display: "STALE PLATE", sourceMode: "live",
          source: "webcam", evidenceType: "live_ocr", visitId: "STALE-VISIT",
          commandId: "STALE-COMMAND", bay: "S-99", student: null
        },
        authorizationHistory: []
      })
    });
    await wait(500);
    assert.equal(await stale.evaluate(() => state.server && state.server.lane), "exit");
    assert.notEqual(
      await stale.evaluate(() => state.authorization && state.authorization.authorizationId),
      "STALE-AUTH",
      "stale auth response must not overwrite the selected lane"
    );
    assert(!(await stale.locator("#result").innerText()).includes("STALE"));
    await stale.close();

    // V3-04: an application-level rejection must stop automatic recovery and
    // must never be reported as a confirmed crossing or movement.
    const rejected = await openPage(context, "gate-rejected-ack@1280x850");
    await rejected.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await rejected.locator("#ackBtn").waitFor({ timeout: 15000 });
    let rejectedAcks = 0;
    let rejectedCrosses = 0;
    const rejectAck = route => {
      rejectedAcks += 1;
      return route.fulfill({
        status: 200, contentType: "application/json",
        body: JSON.stringify({ ok: false, reason: "application rejection" })
      });
    };
    const countRejectCross = route => { rejectedCrosses += 1; return route.continue(); };
    await rejected.route("**/api/gate/ack", rejectAck);
    await rejected.route("**/api/gate/cross", countRejectCross);
    recoveryResult = await sendCameraEvent(
      "PQR1122", "entrance", "browser-v3-reject-" + liveRun
    );
    assert.equal(recoveryResult.ok, true, JSON.stringify(recoveryResult));
    await rejected.waitForFunction(() =>
      (document.querySelector("#crossStatus")?.textContent || "").includes("application rejection"),
      null, { timeout: 15000 }
    );
    assert.equal(rejectedAcks, 1);
    assert.equal(rejectedCrosses, 0, "rejected ack must not start a crossing");
    assert(!(await rejected.locator("#crossStatus").innerText()).includes("Simulated crossing confirmed"));
    records = await visitRecords("PQR1122");
    assert.equal(records.length, 1);
    assert.equal(records[0].status, "hold");

    // Reload without interception: the same live approval completes normally,
    // then the exit releases the hold so all portal counts return to baseline.
    await rejected.unroute("**/api/gate/ack", rejectAck);
    await rejected.unroute("**/api/gate/cross", countRejectCross);
    await rejected.reload({ waitUntil: "domcontentloaded" });
    await rejected.waitForFunction(() => {
      const status = document.querySelector("#crossStatus")?.textContent || "";
      return status.includes("Simulated crossing confirmed") && status.includes("auto-parked");
    }, null, { timeout: 20000 });
    await completeLiveExit(rejected, "PQR1122", "browser-v3-reject-exit-" + liveRun);
    records = await visitRecords("PQR1122");
    assert.equal(records.length, 1);
    assert.equal(records[0].status, "closed");
    await rejected.close();

    // The manual/replay fallback remains separately testable; it is not used to
    // compensate a live camera authorization above.
    const fallback = await openPage(context, "gate-fallback@1280x850");
    await fallback.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await openDetailedGate(fallback);
    const initialFallbackNote = await fallback.locator("#fallbackNote").innerText();
    assert(
      initialFallbackNote.includes("Fallback controls require manual confirmation") ||
      initialFallbackNote.includes("Live worker authorization is active"),
      "Fallback/worker status label required"
    );
    await fallback.locator("#plateInput").fill("TST1234");
    await fallback.locator("#authorizeBtn").click();
    await fallback.waitForFunction(() => !document.querySelector("#ackBtn")?.disabled, null, { timeout: 15000 });
    assert(
      (await fallback.locator("#fallbackNote").innerText()).includes("Fallback controls require manual confirmation"),
      "Manual fallback label required"
    );
    await fallback.locator("#ackBtn").click();
    await fallback.waitForFunction(() => !document.querySelector("#crossBtn")?.disabled, null, { timeout: 15000 });

    let crossCalls = 0;
    const countCross = route => { crossCalls += 1; return route.continue(); };
    await fallback.route("**/api/gate/cross", countCross);
    await fallback.locator("#crossBtn").click();
    await fallback.waitForFunction(() => document.querySelector("#crossStatus")?.textContent.includes("Simulated crossing in 5 seconds"), null, { timeout: 5000 });
    await fallback.locator('#laneSwitch [data-lane="exit"]').click();
    await wait(3500);
    assert.equal(crossCalls, 0, "Lane change must cancel the countdown before any crossing request");

    await fallback.unroute("**/api/gate/cross", countCross);
    await fallback.locator('#laneSwitch [data-lane="entrance"]').click();
    await fallback.waitForFunction(() => !document.querySelector("#crossBtn")?.disabled, null, { timeout: 15000 });
    const countForcedCross = route => route.fulfill({
      status: 409, contentType: "application/json",
      body: JSON.stringify({ error: "forced cross failure" })
    });
    await fallback.route("**/api/gate/cross", countForcedCross);
    await fallback.locator("#crossBtn").click();
    await fallback.waitForFunction(() => document.querySelector("#crossStatus")?.textContent.includes("forced cross failure"), null, { timeout: 15000 });
    await fallback.unroute("**/api/gate/cross", countForcedCross);

    // Finish and release the fallback visit so the entrance lane is free for
    // the assignment proof below.
    await fallback.waitForFunction(() => !document.querySelector("#crossBtn")?.disabled, null, { timeout: 15000 });
    await fallback.locator("#crossBtn").click();
    await fallback.waitForFunction(() => document.querySelector("#crossStatus")?.textContent.includes("Simulated crossing confirmed"), null, { timeout: 15000 });
    await fallback.locator('#laneSwitch [data-lane="exit"]').click();
    await fallback.waitForFunction(() => document.querySelector("#laneLabel")?.textContent.trim() === "Exit", null, { timeout: 15000 });
    await fallback.locator("#plateInput").fill("TST1234");
    await fallback.locator("#authorizeBtn").click();
    await fallback.waitForFunction(() => !document.querySelector("#ackBtn")?.disabled, null, { timeout: 15000 });
    await fallback.locator("#ackBtn").click();
    await fallback.waitForFunction(() => !document.querySelector("#crossBtn")?.disabled, null, { timeout: 15000 });
    await fallback.locator("#crossBtn").click();
    await fallback.waitForFunction(() => document.querySelector("#crossStatus")?.textContent.includes("slot released"), null, { timeout: 15000 });
    await fallback.close();

    // Server-supplied strings must be rendered as text, never as markup.
    const xss = await openPage(context, "gate-xss@1280x850");
    const marker = '<img src=x onerror="window.__parkpulseXss=1">';
    await xss.route("**/api/gate/demo-plates", route => route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({ demoOnly: true, plates: [{
        plate: marker, studentId: "XSS-TEST", sticker: "STK-XSS",
        expiry: "2027-06-30", revoked: false, enrollment: "active"
      }] })
    }));
    await xss.route("**/api/gate/authorize", route => route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({ ok: false, denied: true, reason: marker, display: marker, authorizationId: "x" })
    }));
    await xss.route("**/api/gate/state*", route => route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({
        lane: "entrance", barrier: "closed", pending: [], lastCommand: null,
        visit: null, simulated: false, canAck: false, canCross: false,
        stateVersion: 1,
        authorization: {
          id: "x", decision: "denied", status: "pending", reason: marker,
          display: marker, sourceMode: "manual", source: "manual",
          evidenceType: "manual_entry", visitId: null, commandId: null,
          bay: null, student: null
        },
        authorizationHistory: [{ display: marker, reason: marker, status: "pending" }]
      })
    }));
    await xss.route("**/api/gate/camera/status*", route => route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({
        ok: true, running: true, state: "plate_recognized", mode: "entrance",
        deviceId: marker, source: marker, lane: "entrance", phase: "plate_recognized",
        detail: marker, recognizedPlate: marker, confidence: marker,
        bay: marker, zone: marker, decision: marker, reason: marker,
        captureFps: marker, ocrLatencyMs: marker, framesCaptured: marker, ocrRuns: marker,
        lastFrameAt: Date.now(),
        streamUrl: base + previewPath + "?token=xss-token", streamToken: "xss-token",
        error: null, pid: marker, startedAt: null, updatedAt: null, devices: [],
      }),
    }));
    await xss.route("**/api/gate/camera/preview.mjpg*", route => route.fulfill({
      status: 200,
      contentType: `multipart/x-mixed-replace; boundary=${previewBoundary}`,
      body: previewFrame,
    }));
    await xss.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await openDetailedGate(xss);
    await xss.locator("#demoPlateList .plate-chip").first().waitFor({ timeout: 15000 });
    assert.equal(await xss.locator("#demoPlateList img").count(), 0, "Demo plate text must not become markup");
    assert.equal(await xss.locator("#commandLog img").count(), 0, "History text must not become markup");
    await xss.waitForFunction(expected => document.getElementById("cameraPlate")?.textContent.includes(expected), marker, { timeout: 10000 });
    await reveal(xss, "#cameraDeviceLabel");
    for (const id of ["cameraDeviceLabel", "cameraPlate", "cameraConfidence", "cameraResult",
      "cameraBay", "cameraZone", "cameraLog"]) {
      const shownText = await xss.locator("#" + id).innerText();
      assert(shownText.includes(marker), `${id} must keep literal server text: ${shownText}`);
    }
    assert.equal(await xss.locator('img[src="x"]').count(), 0, "Camera fields must not become markup");
    assert.equal(await xss.locator("#cameraPreview").getAttribute("src"), base + previewPath + "?token=xss-token", "Only the server-issued stream URL becomes an img src");
    await xss.locator("#plateInput").fill("XSS1234");
    await xss.locator("#authorizeBtn").click();
    await xss.locator("#result.denied").waitFor({ timeout: 15000 });
    assert.equal(await xss.locator("#result img").count(), 0, "Result text must not become markup");
    assert((await xss.locator("#result").innerText()).includes(marker), "Literal server text must remain visible");
    assert.equal(await xss.evaluate(() => window.__parkpulseXss || 0), 0, "Injected handler must not run");
    await xss.close();

    // Student compact assignment panel: a real authorized entrance read must
    // produce the plate, bay, zone, state, timestamps and SVG highlight, and
    // a real authorized exit read must clear it again.
    const assignmentGate = await openPage(context, "gate-assignment@1280x850");
    await assignmentGate.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await assignmentGate.locator("#ackBtn").waitFor({ timeout: 15000 });
    const assignmentEntry = await sendCameraEvent(
      "ABC1234", "entrance", "browser-assignment-entry-" + Date.now()
    );
    assert.equal(assignmentEntry.ok, true, JSON.stringify(assignmentEntry));
    await assignmentGate.waitForFunction(() => {
      const status = document.querySelector("#crossStatus")?.textContent || "";
      return status.includes("Simulated crossing confirmed") && status.includes("auto-parked");
    }, null, { timeout: 20000 });
    await student.waitForFunction(() => Boolean(document.querySelector("#myAssignment")?.dataset.assignmentBay), null, { timeout: 15000 });
    await student.waitForFunction(() => {
      const row = [...document.querySelectorAll("#myAssignment tr")]
        .find(node => node.querySelector("th")?.textContent.trim() === "Entry time");
      const value = row?.querySelector("td")?.textContent.trim();
      return value && !["—", "Not yet recorded"].includes(value);
    }, null, { timeout: 15000 });
    const panel = student.locator("#myAssignment");
    const assignedBay = await panel.getAttribute("data-assignment-bay");
    assert.match(assignedBay, /^S-\d{2}$/, "Assignment panel must expose the bay");
    const panelRows = await panel.locator("tr").evaluateAll(rows => Object.fromEntries(rows.map(row => [
      row.querySelector("th")?.textContent.trim(),
      row.querySelector("td")?.textContent.trim(),
    ])));
    assert.equal(panelRows.Plate, "ABC1234", "Assignment plate required");
    assert.equal(panelRows.Bay, assignedBay, "Assignment bay row required");
    assert((panelRows.Zone || "").length > 0, "Assignment zone required");
    assert(["Reserved", "Parked"].includes(panelRows.Status), `Assignment status must be Reserved/Parked, got ${panelRows.Status}`);
    for (const key of ["Assignment time", "Entry time"]) {
      assert(panelRows[key] && !["—", "Not yet recorded"].includes(panelRows[key]), `${key} required`);
    }
    assert.equal(await student.locator(".assignment-ring").count(), 1, "SVG assignment ring required");
    assert.equal((await student.locator(".assignment-ring text").textContent()).trim(), assignedBay, "Ring must label the assigned bay");
    assert.equal(await student.locator(`.bay.assigned[aria-label*="${assignedBay}"]`).count(), 1, "Bay grid must highlight the assignment");
    assert.equal(await student.locator(".zone-summary.assigned").count(), 1, "Zone summary must highlight the assignment");
    await shot(student, "student-assigned-1280x850.png", true);
    await assertViewport(student, "student-assigned@1280x850", ["#myAssignment", ".assignment-ring", ".big-number"]);

    // Cross-system agreement: Student, Admin overview/inventory, Gate UI,
    // public summary, reports/export and legacy /api/state must all describe
    // the same counts and the same specific visit/bay.
    const publicSummary = (await apiFetch("/api/public/summary")).json;
    const adminDashboard = (await apiFetch("/api/admin/dashboard", { token: await getAdminToken() })).json;
    const gateState = (await apiFetch("/api/gate/state?lane=entrance")).json;
    const adminLegacy = (await apiFetch("/api/state", { token: await getAdminToken() })).json;
    const studentLegacy = (await apiFetch("/api/state", { token: await getStudentToken() })).json;
    const studentVisit = (await apiFetch("/api/student/visit", { token: await getStudentToken() })).json;
    const adminVisits = (await apiFetch("/api/admin/visits?limit=500", { token: await getAdminToken() })).json.visits;
    const reports = (await apiFetch("/api/admin/reports", { token: await getAdminToken() })).json;
    const studentZoneAvailable = await student.locator(".zone-summary span").evaluateAll(nodes =>
      nodes.reduce((sum, node) => sum + Number((node.textContent.match(/^(\d+)/) || [])[1] || 0), 0));
    assert.equal(studentZoneAvailable, publicSummary.available, "Student zone cards must use authoritative assignable counts");
    const visibleVisit = adminVisits.find(visit => visit.vehicle_plate === "ABC1234" && visit.status === "active");
    assert(visibleVisit, "Active ABC1234 visit must appear in Admin visits");
    assert.equal(visibleVisit.assigned_bay, assignedBay, "Admin visit bay must match the Student panel");
    assert.equal(studentVisit.visit?.assigned_bay, assignedBay, "Student API visit bay must match");
    assert.equal(studentVisit.visit?.vehicle_plate, "ABC1234", "Student API visit plate must match");
    assert.equal(gateState.visit?.bay, assignedBay, "Gate API visit bay must match");
    assert.equal(gateState.lastPlateDecision?.plate, "ABC1234", "Gate API latest plate must match");
    assert.equal(adminDashboard.summary.available, publicSummary.available, "Admin dashboard available count must match public summary");
    assert.equal(adminDashboard.bayCounts.assignable, publicSummary.available, "Admin bay counts must match public summary");
    assert.equal(adminLegacy.state.bayCounts.assignable, publicSummary.available, "Legacy state bay counts must match public summary");
    assert.equal(studentLegacy.state.bayCounts.assignable, publicSummary.available, "Student legacy state bay counts must match public summary");
    assert.equal(adminLegacy.state.bay[assignedBay], "occupied", "Legacy bay map must mark the assigned bay unavailable");
    assert(reports.movements.some(event => event.visit_id === visibleVisit.id && event.bay === assignedBay), "Reports must contain the visit/bay movement");
    assert(JSON.stringify(reports.movements).includes("ABC1234"), "Reports must contain the visit plate");
    await admin.waitForFunction(expected => {
      const values = [...document.querySelectorAll(".metric strong")].map(n => n.textContent.trim());
      return values[1] === String(expected);
    }, publicSummary.available, { timeout: 15000 });
    assert.equal(
      (await admin.locator(".metric strong").first().innerText()).trim(),
      `${publicSummary.occupied} / ${publicSummary.capacity}`,
      "Admin unavailable/capacity metric must match public summary"
    );
    await assignmentGate.waitForFunction(expected => {
      return document.querySelector("#availableCount")?.textContent.trim() === String(expected);
    }, publicSummary.available, { timeout: 15000 });
    const confirmedOccupied = publicSummary.bayCounts.confirmedOccupied;
    assert(Number.isFinite(confirmedOccupied), "Public summary must expose confirmed occupancy");
    assert.equal((await student.locator(".big-number").innerText()).trim(), String(publicSummary.available), "Student count must match public summary");
    assert.equal((await assignmentGate.locator("#occupiedCount").innerText()).trim(), String(confirmedOccupied), "Gate confirmed occupied count must match authoritative bay status");
    assert.equal((await assignmentGate.locator("#reservedCount").innerText()).trim(), String(publicSummary.bayCounts.reserved), "Gate reserved count must match authoritative bay status");
    assert.equal((await assignmentGate.locator("#insideCount").innerText()).trim(), String(publicSummary.vehiclesInside), "Gate inside count must match public summary");
    assert.equal(publicSummary.occupied, publicSummary.bayCounts.unavailable, "Legacy occupied must remain unavailable, not confirmed occupied");
    assert.equal(reports.bayCounts.confirmedOccupied, confirmedOccupied, "Reports must expose confirmed occupancy");
    assert.equal(reports.bayCounts.reserved, publicSummary.bayCounts.reserved, "Reports must expose reserved/held bays");
    assert.equal(
      reports.zones.reduce((sum, zone) => sum + zone.confirmedOccupied, 0),
      confirmedOccupied,
      "Zone report confirmed occupancy must sum to the authoritative total"
    );
    await admin.locator('[data-admin="reports"]').first().click();
    await admin.locator('[data-action="export"]').waitFor({ timeout: 15000 });
    const reportText = await admin.locator("#app").innerText();
    assert(reportText.includes("Recorded unavailable"), "Reports must label the legacy total as recorded unavailable");
    assert(reportText.includes("Confirmed occupied"), "Reports must show confirmed occupancy separately");
    assert(reportText.includes("Reserved / held"), "Reports must show reserved/held separately");
    assert(reportText.includes("Disputed / unknown"), "Reports must show disputed/unknown separately");
    assert(reportText.includes("Vehicles inside"), "Reports must show vehicles inside separately");
    const [download] = await Promise.all([
      admin.waitForEvent("download"),
      admin.locator('[data-action="export"]').click(),
    ]);
    const csv = fs.readFileSync(await download.path(), "utf8").replace(/^\uFEFF/, "");
    assert(csv.includes('"Current occupancy"'), "CSV summary row required for compatibility");
    assert(csv.includes('"Current recorded occupancy (held/disputed/blocked/unknown)"'), "CSV must clarify the recorded unavailable total");
    assert(csv.includes('"Confirmed occupied bays (authoritative status)"'), "CSV must add confirmed occupancy");
    assert(csv.includes('"Reserved / held bays"'), "CSV must add reserved/held bays");
    assert(csv.includes(`"${assignedBay}"`), "CSV must include the specific visited bay");
    assert(csv.split(/\r?\n/).some(line => line.includes('"SUMMARY"') && line.includes(`"${publicSummary.occupied}"`)), "CSV occupancy must match public summary");
    await admin.locator('[data-admin="overview"]').first().click();

    await completeLiveExit(assignmentGate, "ABC1234", "browser-assignment-exit-" + Date.now());
    await student.waitForFunction(() => Boolean(document.querySelector("#myAssignment .empty")), null, { timeout: 15000 });
    assert.equal(await student.locator(".assignment-ring").count(), 0, "Assignment ring must clear after exit");
    assert.equal(await student.locator(".bay.assigned").count(), 0, "Bay highlight must clear after exit");
    assert.equal(
      Number((await student.locator(".big-number").innerText()).trim()),
      publicSummary.available + 1,
      "Assignment exit must restore the bay to availability"
    );
    await assignmentGate.close();

    // A malformed/disputed bay observation must make the bay unavailable and
    // must be reflected in the Admin inventory and public counts.
    const beforeDispute = (await apiFetch("/api/public/summary")).json;
    const disputeState = (await apiFetch("/api/state", { token: await getAdminToken() })).json;
    const disputeVisits = (await apiFetch("/api/admin/visits?limit=500", { token: await getAdminToken() })).json.visits;
    const busyBays = new Set(disputeVisits
      .filter(visit => !["closed", "cancelled"].includes(visit.status))
      .map(visit => visit.assigned_bay));
    const disputeBay = Object.keys(disputeState.state.bay)
      .find(bay => disputeState.state.bay[bay] === "available" && !busyBays.has(bay));
    assert(disputeBay, "An unassigned available bay is required for the disputed observation proof");
    const dispute = await apiFetch("/api/vision/event", {
      method: "POST",
      headers: { "X-Camera-Key": keys["CAM-BAY-UPPER"] },
      body: {
        type: "BAY_OBSERVATION", deviceId: "CAM-BAY-UPPER",
        eventId: "browser-dispute-" + Date.now(), observedAt: Date.now(),
        sourceMode: "synthetic", source: "synthetic", simulated: true,
        bayId: disputeBay, status: "occupied",
      },
    });
    assert.equal(dispute.status, 200, dispute.text);
    const afterDispute = (await apiFetch("/api/public/summary")).json;
    assert.equal(afterDispute.available, beforeDispute.available - 1, "Disputed bay must not be assignable");
    assert(afterDispute.bayCounts.disputed >= 1, "Disputed bay must be counted");
    const disputedLegacy = (await apiFetch("/api/state", { token: await getAdminToken() })).json;
    assert.equal(disputedLegacy.state.bay[disputeBay], "occupied", "Legacy map must treat the disputed bay as unavailable");
    assert(afterDispute.bayCounts.unknown >= 1, "Bay counts must record the unknown observation");
    await admin.locator('[data-admin="spaces"]').first().click();
    assert((await admin.locator("#app").innerText()).includes("held, disputed, blocked and unknown bays are not assignable"), "Inventory must explain non-assignable bays");
    await checkAdminTab(admin, "spaces", "admin@1280x850");
    await admin.locator('[data-admin="overview"]').first().click();

    // UAT-04: an Admin-created camera authenticates by key only, and its key,
    // hash and embedded secret never appear in camera listings.
    uatCameraId = "CAM-UAT-" + process.pid;
    const createdCamera = await apiFetch("/api/admin/cameras", {
      method: "POST", token: await getAdminToken(),
      body: {
        id: uatCameraId, name: "UAT browser camera", location: "Test entrance",
        deviceType: "entrance",
        configJson: JSON.stringify({ apiKey: "UAT-SECRET-MARKER", roi: "0,0,1,1" }),
      },
    });
    assert.equal(createdCamera.status, 201, createdCamera.text);
    assert(!JSON.stringify(createdCamera.json).toLowerCase().includes("key"), "Create response must not contain key material");
    const refreshedKeys = JSON.parse(fs.readFileSync(keyPath, "utf8"));
    const uatKey = refreshedKeys[uatCameraId];
    assert(uatKey && uatKey.length >= 24, "UAT camera key must be provisioned locally");
    const uatHash = crypto.createHash("sha256").update(uatKey).digest("hex");
    const heartbeatBase = {
      type: "HEARTBEAT", deviceId: uatCameraId, eventId: "browser-uat-heartbeat-" + Date.now(),
      observedAt: Date.now(), sourceMode: "live", source: "webcam", simulated: false,
    };
    const keyless = await apiFetch("/api/vision/event", { method: "POST", body: heartbeatBase });
    assert.equal(keyless.status, 401, keyless.text);
    const wrongKey = await apiFetch("/api/vision/event", {
      method: "POST", body: heartbeatBase, headers: { "X-Camera-Key": "wrong-key" },
    });
    assert.equal(wrongKey.status, 401, wrongKey.text);
    const acceptedHeartbeat = await apiFetch("/api/vision/event", {
      method: "POST", body: heartbeatBase, headers: { "X-Camera-Key": uatKey },
    });
    assert.equal(acceptedHeartbeat.status, 200, acceptedHeartbeat.text);
    const cameraList = (await apiFetch("/api/admin/cameras", { token: await getAdminToken() })).json;
    const cameraPayload = JSON.stringify(cameraList);
    assert(!cameraPayload.includes("api_key_hash"), "Camera listing must omit key hashes");
    assert(!cameraPayload.includes("UAT-SECRET-MARKER"), "Camera listing must redact config secrets");
    assert(!cameraPayload.includes(uatKey), "Camera listing must not contain the key");
    assert(!cameraPayload.includes(uatHash), "Camera listing must not contain the key hash");
    assert(cameraPayload.includes("[redacted]"), "Camera listing must show redaction marker");

    // UAT-06: malformed settings are rejected as 4xx without mutating prior
    // settings, and queue observations continue to work without a 500.
    const beforeSettings = (await apiFetch("/api/admin/settings", { token: await getAdminToken() })).json.settings;
    const malformedSettings = [
      { queue_bands: { LOW: "0-1", MODERATE: "2-3", HEAVY: "4-999" } },
      { auto_release_bay: "maybe" },
      { pilot_notes: [] },
    ];
    for (const bad of malformedSettings) {
      const result = await apiFetch("/api/admin/settings", {
        method: "POST", token: await getAdminToken(), body: bad,
      });
      assert(result.status >= 400 && result.status < 500, `Malformed settings must be 4xx: ${result.text}`);
    }
    const afterBadSettings = (await apiFetch("/api/admin/settings", { token: await getAdminToken() })).json.settings;
    assert.deepEqual(afterBadSettings, beforeSettings, "Malformed settings must not overwrite prior settings");
    const queueObservation = await apiFetch("/api/vision/event", {
      method: "POST",
      headers: { "X-Camera-Key": keys["CAM-QUEUE"] },
      body: {
        type: "QUEUE_OBSERVATION", deviceId: "CAM-QUEUE",
        eventId: "browser-queue-" + Date.now(), observedAt: Date.now(),
        sourceMode: "synthetic", source: "synthetic", simulated: true,
        vehicleCount: 3, dwellWindowMs: 2500,
      },
    });
    assert.equal(queueObservation.status, 200, queueObservation.text);

    // The browser must reject malformed facility settings before saving and
    // keep the previous server settings intact. Server-side observations above
    // bump the revision, so let the open Admin page catch up before it saves.
    await waitForAdminSync(admin);
    await admin.locator('[data-admin="settings"]').first().click();
    await admin.locator("#capacity").waitFor({ timeout: 15000 });
    const priorCapacity = await admin.locator("#capacity").inputValue();
    await admin.locator("#capacity").fill("99");
    await admin.locator('[data-action="settings"]').click();
    await admin.locator("#toasts .toast.danger").waitFor({ timeout: 5000 });
    assert((await admin.locator("#toasts").innerText()).includes("between 1 and 34"), "Browser must reject malformed capacity");
    assert.deepEqual((await apiFetch("/api/admin/settings", { token: await getAdminToken() })).json.settings, beforeSettings, "Browser rejection must retain previous settings");
    await admin.locator("#capacity").fill(priorCapacity);
    await waitForAdminSync(admin);
    await admin.locator('[data-action="settings"]').click();
    await admin.waitForFunction(() => !document.querySelector("#toasts .toast.danger"), null, { timeout: 5000 });
    await checkAdminTab(admin, "overview", "admin@1280x850");

    // Real vision_worker.py processes: exact documented commands, an
    // authenticated entrance/exit lifecycle and a rejected lane mismatch.
    const workerGate = await openPage(context, "gate-vision-worker@1280x850");
    await workerGate.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await workerGate.locator("#ackBtn").waitFor({ timeout: 15000 });
    const workerArgs = {
      entrance: ["--source", "synthetic", "--device-id", "CAM-ENTRANCE", "--camera-type", "entrance", "--lane", "entrance", "--server", base, "--plate", "PQR1122", "--once"],
      exit: ["--source", "synthetic", "--device-id", "CAM-EXIT", "--camera-type", "exit", "--lane", "exit", "--server", base, "--plate", "PQR1122", "--once"],
      broken: ["--source", "synthetic", "--device-id", "CAM-EXIT", "--camera-type", "exit", "--lane", "entrance", "--server", base, "--plate", "PQR1122", "--once"],
    };
    const recordsBeforeWorker = (await visitRecords("PQR1122")).length;

    // V5-02: a delivered domain denial remains a successful delivery, with an
    // explicit reason and no misleading None result.
    const deniedWorker = await runWorker([
      "--source", "synthetic", "--device-id", "CAM-ENTRANCE",
      "--camera-type", "entrance", "--lane", "entrance",
      "--server", base, "--plate", "ZZZ9999", "--once",
    ]);
    const deniedOutput = deniedWorker.stdout + deniedWorker.stderr;
    assert.equal(deniedWorker.code, 0, `Delivered denial must be a successful delivery: ${deniedOutput}`);
    assert(/denied|unregistered|not registered/i.test(deniedOutput),
      `Delivered denial must be explicit: ${deniedOutput}`);
    assert(!deniedOutput.includes("-> None"), "Delivered denial must not be reported as None");

    // V5-02: an undelivered one-shot synthetic decision is a process failure,
    // not a successful run with a misleading `-> None` result.
    const unreachableRun = await runWorker([
      "--source", "synthetic", "--device-id", "CAM-ENTRANCE",
      "--camera-type", "entrance", "--lane", "entrance",
      "--server", "http://127.0.0.1:1", "--plate", "ABC1234", "--once",
    ]);
    const unreachableOutput = unreachableRun.stdout + unreachableRun.stderr;
    assert.notEqual(unreachableRun.code, 0,
      `Undelivered synthetic event must fail: ${unreachableOutput}`);
    assert(!unreachableOutput.includes("-> None"), "Worker must not report a None result as success");
    assert(/failed|refused|unreachable|timed out|error|delivery/i.test(unreachableOutput),
      `Worker must explain the delivery failure: ${unreachableOutput}`);
    assert(!unreachableOutput.includes(keys["CAM-ENTRANCE"]), "Worker output must not expose the camera key");

    const brokenRun = await runWorker(workerArgs.broken);
    assert.notEqual(brokenRun.code, 0, "Mismatched lane/camera config must fail");
    assert.equal((await visitRecords("PQR1122")).length, recordsBeforeWorker, "Broken config must not move a vehicle");

    const entranceRun = await runWorker(workerArgs.entrance);
    assert.equal(entranceRun.code, 0, entranceRun.stdout + entranceRun.stderr);
    assert(entranceRun.stdout.includes("Device:  CAM-ENTRANCE"), entranceRun.stdout);
    assert(entranceRun.stdout.includes("Type:    entrance"), entranceRun.stdout);
    assert(entranceRun.stdout.includes("Lane:    entrance"), entranceRun.stdout);
    // --source synthetic is an explicitly labelled fallback, so the kiosk
    // requires the usual manual barrier confirmation for the simulated steps.
    await workerGate.waitForFunction(() =>
      (document.querySelector("#result")?.textContent || "").includes("PQR1122"),
      null, { timeout: 20000 });
    assert.equal(await workerGate.locator("#autoPlate").innerText(), "PQR1122", "Worker plate must reach the kiosk");
    assert((await workerGate.locator("#autoDetection").innerText()).length > 0, "Worker decision evidence must be displayed");
    await workerGate.waitForFunction(() => !document.querySelector("#ackBtn")?.disabled, null, { timeout: 15000 });
    await workerGate.locator("#ackBtn").click();
    await workerGate.waitForFunction(() => !document.querySelector("#crossBtn")?.disabled, null, { timeout: 15000 });
    await workerGate.locator("#crossBtn").click();
    await workerGate.waitForFunction(() => {
      const status = document.querySelector("#crossStatus")?.textContent || "";
      return status.includes("Simulated crossing confirmed") && status.includes("auto-parked");
    }, null, { timeout: 20000 });
    const workerRecords = await visitRecords("PQR1122");
    assert.equal(workerRecords.length, recordsBeforeWorker + 1, "Worker entrance must create one visit");
    assert.equal(workerRecords[0].status, "active", "Worker entrance must park the vehicle");

    await workerGate.locator('#laneSwitch [data-lane="exit"]').click();
    await workerGate.waitForFunction(() => document.querySelector("#laneLabel")?.textContent.trim() === "Exit", null, { timeout: 15000 });
    const exitRun = await runWorker(workerArgs.exit);
    assert.equal(exitRun.code, 0, exitRun.stdout + exitRun.stderr);
    assert(exitRun.stdout.includes("Device:  CAM-EXIT"), exitRun.stdout);
    assert(exitRun.stdout.includes("Type:    exit"), exitRun.stdout);
    assert(exitRun.stdout.includes("Lane:    exit"), exitRun.stdout);
    await workerGate.waitForFunction(() =>
      (document.querySelector("#result")?.textContent || "").includes("PQR1122"),
      null, { timeout: 20000 });
    await workerGate.waitForFunction(() => !document.querySelector("#ackBtn")?.disabled, null, { timeout: 15000 });
    await workerGate.locator("#ackBtn").click();
    await workerGate.waitForFunction(() => !document.querySelector("#crossBtn")?.disabled, null, { timeout: 15000 });
    await workerGate.locator("#crossBtn").click();
    await workerGate.waitForFunction(() => {
      const status = document.querySelector("#crossStatus")?.textContent || "";
      return status.includes("Simulated crossing confirmed") && status.includes("slot released");
    }, null, { timeout: 20000 });
    assert.equal((await visitRecords("PQR1122"))[0].status, "closed", "Worker exit must close the visit");
    await workerGate.close();

    // Secondary viewports: named screenshots, key visibility and no page
    // horizontal overflow. Every Admin section is also exercised at mobile.
    const wideContext = await browser.newContext({ viewport: { width: 1366, height: 768 }, timezoneId: "Asia/Manila" });
    const wideAdmin = await openPage(wideContext, "admin@1366x768");
    await login(wideAdmin, "/admin", "admin.demo", "DemoAdmin#26");
    await wideAdmin.locator(".metric strong").first().waitFor({ timeout: 15000 });
    await checkAdminTab(wideAdmin, "overview", "admin@1366x768");
    await shot(wideAdmin, "admin-overview-1366x768.png", true);

    const wideGate = await openPage(wideContext, "gate@1366x768");
    await wideGate.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await wideGate.locator("#autoPlate").waitFor({ timeout: 15000 });
    await assertViewport(wideGate, "gate-standard@1366x768", ["#automationPanel", "#laneSwitch", "#barrier", "#autoBay"]);
    const standardBoxes = await wideGate.evaluate(() => Object.fromEntries(
      ["autoPlate", "autoDecision", "autoBay", "barrier"].map(id => {
        const rect = document.getElementById(id)?.getBoundingClientRect();
        return [id, rect ? { top: rect.top, bottom: rect.bottom } : null];
      })
    ));
    for (const [id, rect] of Object.entries(standardBoxes)) {
      assert(rect && rect.top >= 0 && rect.bottom <= 768,
        `${id} must be inside the initial 1366x768 laptop viewport (Standard view): ${JSON.stringify(standardBoxes)}`);
    }
    await openDetailedGate(wideGate);
    await assertViewport(wideGate, "gate@1366x768", ["#automationPanel", ".decision-strip", "#laneSwitch", "#barrier", "#autoBay"]);
    const primaryBoxes = await wideGate.evaluate(() => Object.fromEntries(
      ["autoPlate", "autoDecision", "autoBay", "barrier"].map(id => {
        const rect = document.getElementById(id)?.getBoundingClientRect();
        return [id, rect ? { top: rect.top, bottom: rect.bottom } : null];
      })
    ));
    for (const [id, rect] of Object.entries(primaryBoxes)) {
      assert(rect && rect.top >= 0 && rect.bottom <= 768,
        `${id} must be inside the initial 1366x768 laptop viewport (Detailed view): ${JSON.stringify(primaryBoxes)}`);
    }
    await shot(wideGate, "gate-1366x768.png", true);
    await wideGate.close();
    await wideContext.close();

    const mobileContext = await browser.newContext({
      viewport: { width: 390, height: 844 }, timezoneId: "Asia/Manila",
      isMobile: true, hasTouch: true,
    });
    const mobileStudent = await openPage(mobileContext, "student@390x844");
    await login(mobileStudent, "/student", "202600001", "DemoStudent#26");
    await mobileStudent.locator(".big-number").waitFor({ timeout: 15000 });
    await assertViewport(mobileStudent, "student@390x844", ["#myAssignment", ".big-number"]);
    await shot(mobileStudent, "student-mobile-390x844.png", true);

    const mobileGate = await openPage(mobileContext, "gate@390x844");
    await mobileGate.goto(base + "/gate", { waitUntil: "domcontentloaded" });
    await mobileGate.locator("#automationPanel").waitFor({ timeout: 15000 });
    await assertViewport(mobileGate, "gate-standard@390x844", ["#automationPanel", "#laneSwitch", "#cameraStrip", "#barrier"]);
    await openDetailedGate(mobileGate);
    assert.equal(await mobileGate.locator("#modeSelect").inputValue(), "manual", "Fallback mode must remain visible at mobile");
    assert((await mobileGate.locator("#fallbackNote").innerText()).length > 0, "Fallback note must remain visible at mobile");
    await assertViewport(mobileGate, "gate@390x844", ["#automationPanel", ".decision-strip", "#laneSwitch", "#plateInput", "#workflow"]);
    await shot(mobileGate, "gate-mobile-390x844.png", true);
    await assertViewport(mobileGate, "gate-camera-mobile@390x844", ["#cameraStrip", "#cameraDevice", "#cameraLaneSelect"]);
    assert.equal(await mobileGate.locator("#cameraPreview").isVisible(), false, "Mobile preview stays hidden while idle");
    await shot(mobileGate, "gate-camera-mobile-390x844.png", true);

    const mobileAdmin = await openPage(mobileContext, "admin@390x844");
    await login(mobileAdmin, "/admin", "admin.demo", "DemoAdmin#26");
    await mobileAdmin.locator(".metric strong").first().waitFor({ timeout: 15000 });
    for (const tab of ADMIN_TABS) await checkAdminTab(mobileAdmin, tab, "admin@390x844");
    await checkAdminTab(mobileAdmin, "overview", "admin@390x844");
    await shot(mobileAdmin, "admin-overview-390x844.png", true);
    await mobileContext.close();

    // OPTIONAL physical/local check. Opt in with PARKPULSE_REAL_CAMERA_TEST=1;
    // the default suite never touches a real webcam or claims printed-plate
    // recognition. This only proves the localhost preview wiring end to end.
    if (process.env.PARKPULSE_REAL_CAMERA_TEST === "1") {
      const realStart = await apiFetch("/api/gate/camera/start", {
        method: "POST",
        body: { mode: "entrance", source: "webcam:0", deviceIndex: 0 },
      });
      assert(realStart.status === 200 || realStart.status === 409, realStart.text);
      const realCam = await openPage(context, "gate-camera-real@1280x850");
      await realCam.goto(base + "/gate", { waitUntil: "domcontentloaded" });
      await realCam.waitForFunction(() => {
        const img = document.getElementById("cameraPreview");
        return img && !img.hidden && img.complete && img.naturalWidth > 0;
      }, null, { timeout: 30000 });
      const realStatus = (await apiFetch("/api/gate/camera/status")).json;
      assert.equal(
        await realCam.locator("#cameraPreview").getAttribute("src"),
        new URL(realStatus.streamUrl, base).href,
        "Real preview src must be the server-issued localhost stream URL"
      );
      await shot(realCam, "gate-camera-real-1280x850.png", true);
      await realCam.close();
      const realStop = await apiFetch("/api/gate/camera/stop", { method: "POST" });
      assert.equal(realStop.status, 200, realStop.text);
    }

    for (const { label, issues } of trackedPages) {
      assert.deepEqual(issues, [], `${label} had unexpected console/page/network failures: ${issues.join(" | ")}`);
    }

    console.log("PASS browser: Home/Gate navigation, presentation boards and Guard retired, manual entry/exit updates Student, Admin registry/cameras/visits/settings, authenticated live camera entry→auto-park→exit→slot-release with no manual reauthorization, V3 transient ack/crossing recovery with stable request identity and stale/application rejection safety, fallback countdown cancel and honest cross errors, safe text rendering, compact Student assignment panel plate/bay/zone/state/times/SVG ring with automatic clearing, Gate automation-first evidence/decision/barrier/workflow panel with real localhost MJPEG preview wiring from the managed worker, V6 camera lane switching that restarts one local worker without carrying entrance OCR into exit, V6 stale-frame/disconnect handling with exact worker errors and no extra authorize/cross calls, preserved live-OCR-versus-simulated provenance separation, V5 valid elapsed-time formatting and no NaN/Invalid Date rendering, V5 non-overlapping confirmed/reserved/unavailable counts in Gate/reports/CSV, V5 unrelated denial separated from actionable approval, V5 undelivered synthetic worker exits nonzero without `-> None`, readable full-width Admin registry with collapsible add form, all 12 Admin sections at desktop/mobile with unsaved-draft and modal focus checks, camerakey heartbeat auth/redaction, malformed settings and queue observation validation, real vision_worker entrance/exit and lane-mismatch rejection, cross-system count/visit/bay agreement across Student/Admin/Gate/public summary/reports/CSV/legacy state, screenshot viewports 1280x850/1366x768/390x844, zero unexpected console/page/network failures");
  } finally {
    if (browser) await browser.close();
    server.kill("SIGTERM");
    try { fs.writeFileSync(keyPath, originalKeyFile); } catch {}
    try { fs.unlinkSync(dbPath); } catch {}
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
