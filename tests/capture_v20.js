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
      await shot(page, route === "/student" ? "student-login-capture.png" : "admin-login-capture.png", true);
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
      await wait(300);
      await shot(admin, "admin-"+tab+"-capture.png", true);
      if (tab === "flags") await shot(admin, "admin-discrepancies-1280x850.png", true);
    }
    await checkAdminTab(admin, "overview", "admin@1280x850");
    await assertNoBadDates(admin, "admin@1280x850");


    await checkAdminTab(admin,"registry","capture");
    await admin.locator('.registry-edit').filter({hasText:"Manage record · 202600008"}).locator("summary").click();
    await shot(admin,"admin-registry-edit-capture.png",true);
    await admin.locator('[data-action="toggle-registry-add"]').click();
    await shot(admin,"admin-registry-add-capture.png",true);
    await admin.locator('[data-action="toggle-registry-add"]').click();
    const gate = await openPage(context,"gate");
    await gate.goto(base+"/gate",{waitUntil:"domcontentloaded"});
    await gate.locator("#automationPanel").waitFor();
    await wait(500);
    await shot(gate,"local-gate-standard-capture.png",true);
    await openDetailedGate(gate);
    await reveal(gate,"#modeSelect");
    await shot(gate,"local-gate-detailed-capture.png",true);
    for(const plate of ["VWX5566","BCD9900","ZZZ9999"]){
      await gate.locator("#plateInput").fill(plate);
      await gate.locator("#authorizeBtn").click();
      await gate.locator("#result.denied").waitFor();
      await gate.waitForFunction(p=>document.querySelector("#latestPlate")?.textContent===p,plate);
      await shot(gate,"local-denied-"+plate+"-capture.png",true);
      await gate.locator("#resetBtn").click();
    }
    await gate.locator("#plateInput").fill("ABC1234");
    await gate.locator("#authorizeBtn").click();
    await gate.locator("#result.ok").waitFor();
    await gate.waitForFunction(()=>!document.querySelector("#ackBtn")?.disabled);
    await shot(gate,"local-entry-approved-capture.png",true);
    await gate.locator("#ackBtn").click();
    await gate.waitForFunction(()=>!document.querySelector("#crossBtn")?.disabled);
    await gate.locator("#crossBtn").click();
    await gate.waitForFunction(()=>document.querySelector("#crossStatus")?.textContent.includes("Simulated crossing confirmed"),null,{timeout:15000});
    await student.waitForFunction(()=>document.querySelector("#myAssignment")?.innerText.includes("ABC1234"),null,{timeout:15000});
    await shot(student,"student-assigned-capture.png",true);
    await shot(gate,"local-entry-completed-capture.png",true);
    for(const tab of ["overview","spaces","flags","logs","analytics","reports","visits"]){
      await checkAdminTab(admin,tab,"populated");
      await wait(350); await shot(admin,"admin-"+tab+"-populated-capture.png",true);
    }
    await gate.locator('#laneSwitch [data-lane="exit"]').click();
    await gate.locator("#plateInput").fill("ABC1234");
    await gate.locator("#authorizeBtn").click();
    await gate.locator("#result.ok").waitFor();
    await gate.waitForFunction(()=>!document.querySelector("#ackBtn")?.disabled);
    await shot(gate,"local-exit-approved-capture.png",true);
    await gate.locator("#ackBtn").click();
    await gate.waitForFunction(()=>!document.querySelector("#crossBtn")?.disabled);
    await gate.locator("#crossBtn").click();
    await gate.waitForFunction(()=>document.querySelector("#crossStatus")?.textContent.includes("slot released"),null,{timeout:15000});
    await shot(gate,"local-exit-completed-capture.png",true);
    await student.waitForFunction(()=>document.querySelector("#myAssignment .empty"),null,{timeout:15000});
    await shot(student,"student-after-exit-capture.png",true);
    console.log("PASS screenshot evidence captured from isolated V20 local database");
  } finally {
    if(browser) await browser.close();
    server.kill();
    fs.writeFileSync(keyPath,originalKeyFile);
    for(const suffix of ["","-wal","-shm"])try{fs.unlinkSync(dbPath+suffix)}catch{}
  }
}
main().catch(e=>{console.error(e);process.exitCode=1});
