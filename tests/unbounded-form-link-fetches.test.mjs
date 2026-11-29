// Spec for the form-link HEAD fan-out in every packaged content script.
//
// These tests fail while a content script injected on <all_urls> treats
// keyword links as forms and calls fetch() on each one, then does it again
// on every DOM mutation. They pass when both of the following hold:
//
// 1. Loading a page and changing its DOM does not send any HEAD request.
//    Validation waits until the extension asks the content script to scan
//    (runtime message type SCAN_FOR_PDFS).
// 2. One SCAN_FOR_PDFS round sends at most MAX_EXPLICIT_HEAD_REQUESTS HEAD
//    requests, and a DOM mutation does not start another round.
//
// The Firefox package is loaded through a Chrome MV3 wrapper because its
// manifest uses background.scripts. The wrapper serves the product content
// script unchanged and aliases browser to chrome. performDeepScan in the
// Clean and Firefox scripts is not driven here; it calls the same
// findPdfLinks path these tests exercise.

import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

const FORM_LINKS = 12;
const CROSS_LINKS = 6;
const TEXT_LINKS = 6;
const PLAIN_LINKS = 3;
const EXCLUDED_LINKS = 3;
const PDF_LINKS = 3;
const EXPECTED_ANCHORS =
  FORM_LINKS + CROSS_LINKS + TEXT_LINKS + PLAIN_LINKS + EXCLUDED_LINKS + PDF_LINKS;

// A single user-requested scan may validate a bounded handful of links.
// Twelve same-origin form links are on the fixture page, so an uncapped
// scan cannot satisfy this.
const MAX_EXPLICIT_HEAD_REQUESTS = 8;

const HEAD_DELAY_MS = 400;
const OBSERVE_MS = 2500;
const EXTENSION_NAME = "Form Genome PDF Analyzer";

const PACKAGES = [
  "FormGenome_Extension_Final_Fixed",
  "FormGenome_Extension_Data_Fix",
  "extracted_chrome_share",
  ".",
  "FormGenome_Extension_Normalization_Fix",
  "FormGenome_Extension_Final_Debug",
  "FormGenome_Extension_Batch_Fix",
  "FormGenome_Extension_Clean",
];

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function pageHtml(sameOrigin, crossOrigin) {
  const links = [];
  for (let i = 0; i < FORM_LINKS; i++) {
    links.push(`<a href="${sameOrigin}/form/slug-${i}">Read</a>`);
  }
  for (let i = 0; i < CROSS_LINKS; i++) {
    links.push(`<a href="${crossOrigin}/form/cross-${i}">Read</a>`);
  }
  for (let i = 0; i < TEXT_LINKS; i++) {
    links.push(`<a href="${sameOrigin}/files/text-${i}">application</a>`);
  }
  for (let i = 0; i < PLAIN_LINKS; i++) {
    links.push(`<a href="${sameOrigin}/files/plain-${i}">Pricing</a>`);
  }
  for (let i = 0; i < EXCLUDED_LINKS; i++) {
    links.push(`<a href="${sameOrigin}/form/excluded-${i}.html">Form</a>`);
  }
  for (let i = 0; i < PDF_LINKS; i++) {
    links.push(`<a href="${sameOrigin}/files/direct-${i}.pdf">Guide</a>`);
  }
  return `<!DOCTYPE html><html><head><title>form links</title></head><body>
${links.join("\n")}
<script>
  setTimeout(() => document.body.appendChild(document.createTextNode("m1")), 500);
  setTimeout(() => document.body.appendChild(document.createTextNode("m2")), 1000);
</script>
</body></html>`;
}

function classify(url) {
  let pathname = "";
  try {
    pathname = new URL(url).pathname;
  } catch {
    return "other";
  }
  if (pathname.startsWith("/form/slug-")) return "slug";
  if (pathname.startsWith("/form/cross-")) return "cross";
  if (pathname.startsWith("/files/text-")) return "text";
  if (pathname.startsWith("/files/plain-")) return "plain";
  if (pathname.startsWith("/form/excluded-")) return "excluded";
  if (pathname.startsWith("/files/direct-")) return "pdf";
  return "other";
}

function listen(handler) {
  const server = http.createServer(handler);
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve(server));
  });
}

const sameServer = await listen((req, res) => handleRequest(req, res, "same"));
const crossServer = await listen((req, res) => handleRequest(req, res, "cross"));
const samePort = sameServer.address().port;
const crossPort = crossServer.address().port;
const sameOrigin = `http://127.0.0.1:${samePort}`;
const crossOrigin = `http://127.0.0.1:${crossPort}`;

function handleRequest(req, res) {
  const pathname = new URL(req.url, sameOrigin).pathname;
  if (pathname === "/visit" || pathname === "/explicit") {
    res.writeHead(200, {
      "content-type": "text/html; charset=utf-8",
      "cache-control": "no-store",
    });
    res.end(pageHtml(sameOrigin, crossOrigin));
    return;
  }
  setTimeout(() => {
    if (res.writableEnded) return;
    res.writeHead(200, {
      "content-type": "text/html; charset=utf-8",
      "access-control-allow-origin": "*",
      "cache-control": "no-store",
    });
    res.end(req.method === "HEAD" ? undefined : "ok");
  }, HEAD_DELAY_MS);
}

let debugPort = 9460;
let chromeChain = Promise.resolve();

function withChrome(work) {
  const run = chromeChain.then(work, work);
  chromeChain = run.then(
    () => {},
    () => {}
  );
  return run;
}

function launchChrome() {
  const port = debugPort++;
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "fg-link-fetch-"));
  const chrome = spawn(
    "google-chrome",
    [
      "--headless=new",
      "--disable-gpu",
      "--no-sandbox",
      "--disable-dev-shm-usage",
      "--no-first-run",
      "--no-default-browser-check",
      "--disable-sync",
      "--enable-unsafe-extension-debugging",
      `--remote-debugging-port=${port}`,
      `--user-data-dir=${profile}`,
      "about:blank",
    ],
    { detached: true, stdio: "ignore" }
  );
  chrome.unref();
  return {
    port,
    async close() {
      try {
        process.kill(-chrome.pid, "SIGKILL");
      } catch {
        try {
          chrome.kill("SIGKILL");
        } catch {
          // already gone
        }
      }
      fs.rmSync(profile, { recursive: true, force: true });
    },
  };
}

async function waitForJson(url) {
  for (let attempt = 0; attempt < 50; attempt++) {
    try {
      const response = await fetch(url);
      if (response.ok) return response.json();
    } catch {
      // Chrome is still binding the port.
    }
    await delay(100);
  }
  throw new Error(`Chrome debugging port did not open: ${url}`);
}

function connectCdp(wsUrl) {
  const ws = new WebSocket(wsUrl);
  let nextId = 0;
  const pending = new Map();
  const events = [];
  ws.addEventListener("message", (event) => {
    const message = JSON.parse(event.data);
    if (message.id && pending.has(message.id)) {
      const { resolve, reject } = pending.get(message.id);
      pending.delete(message.id);
      if (message.error) reject(new Error(JSON.stringify(message.error)));
      else resolve(message.result);
    } else if (message.method) {
      events.push(message);
    }
  });
  function cdp(method, params, sessionId) {
    const id = ++nextId;
    return new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject });
      const payload = { id, method, params };
      if (sessionId) payload.sessionId = sessionId;
      ws.send(JSON.stringify(payload));
    });
  }
  return new Promise((resolve, reject) => {
    ws.addEventListener("open", () => resolve({ ws, cdp, events }));
    ws.addEventListener("error", () => reject(new Error("CDP websocket failed")));
  });
}

async function waitForContentScript(events, sessionId) {
  const deadline = Date.now() + 8000;
  while (Date.now() < deadline) {
    const created = events.find(
      (event) =>
        event.method === "Runtime.executionContextCreated" &&
        event.sessionId === sessionId &&
        event.params?.context?.name === EXTENSION_NAME
    );
    if (created) return created.params.context;
    await delay(50);
  }
  throw new Error("content script isolated world was not created");
}

function headCounts(events, sessionId) {
  const counts = {
    slug: 0,
    cross: 0,
    text: 0,
    plain: 0,
    excluded: 0,
    pdf: 0,
    other: 0,
    total: 0,
  };
  const seen = new Set();
  for (const event of events) {
    if (event.method !== "Network.requestWillBeSent") continue;
    if (event.sessionId !== sessionId) continue;
    const request = event.params?.request;
    if (!request || request.method !== "HEAD") continue;
    const kind = classify(request.url);
    counts[kind] += 1;
    counts.total += 1;
    seen.add(`${kind} ${request.url}`);
  }
  counts.implicit = counts.slug + counts.cross + counts.text;
  counts.controls = counts.plain + counts.excluded + counts.pdf;
  counts.uniqueImplicit = [...seen].filter((entry) => /^(slug|cross|text) /.test(entry)).length;
  return counts;
}

function formatCounts(counts) {
  return `implicit HEAD requests=${counts.implicit} (slug=${counts.slug}, cross-origin=${counts.cross}, text-keyword=${counts.text}, unique=${counts.uniqueImplicit}); controls=${counts.controls}`;
}

async function openPage(cdp, events, pathname) {
  const { targetId } = await cdp("Target.createTarget", { url: "about:blank" });
  const { sessionId } = await cdp("Target.attachToTarget", { targetId, flatten: true });
  await cdp("Network.enable", {}, sessionId);
  await cdp("Page.enable", {}, sessionId);
  await cdp("Runtime.enable", {}, sessionId);
  const nonce = `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  await cdp("Page.navigate", { url: `${sameOrigin}${pathname}?n=${nonce}` }, sessionId);
  const context = await waitForContentScript(events, sessionId);
  const anchors = await cdp(
    "Runtime.evaluate",
    {
      expression: "document.querySelectorAll('a[href]').length",
      returnByValue: true,
    },
    sessionId
  );
  assert.equal(
    anchors.result?.value,
    EXPECTED_ANCHORS,
    "fixture page did not expose the form links the content script scans"
  );
  return { targetId, sessionId, context };
}

async function dispatchScan(cdp, swSession) {
  // Resolve as soon as the messages are sent. The content-script reply waits
  // for every HEAD request, and that pile-up is what the assertion measures.
  const expression = `new Promise((resolve) => {
    globalThis.__scanResults = [];
    chrome.tabs.query({}, (tabs) => {
      const ids = (tabs || []).map((tab) => tab.id).filter((id) => id != null);
      for (const id of ids) {
        chrome.tabs.sendMessage(id, { type: "SCAN_FOR_PDFS" }, (response) => {
          globalThis.__scanResults.push({
            err: (chrome.runtime.lastError && chrome.runtime.lastError.message) || "",
            pdfs: response && Array.isArray(response.pdfs) ? response.pdfs.length : null,
            isPdfPage: response ? Boolean(response.isPdfPage) : null
          });
        });
      }
      resolve(JSON.stringify({ dispatched: ids.length }));
    });
  })`;
  const evaluated = await cdp(
    "Runtime.evaluate",
    { expression, awaitPromise: true, returnByValue: true },
    swSession
  );
  const value = evaluated.result?.value;
  if (typeof value !== "string") {
    throw new Error(`SCAN_FOR_PDFS dispatch failed: ${JSON.stringify(evaluated)}`);
  }
  const dispatched = JSON.parse(value);
  if (!dispatched.dispatched) {
    throw new Error("SCAN_FOR_PDFS was not sent to any tab");
  }
  return dispatched;
}

async function scanResults(cdp, swSession) {
  const evaluated = await cdp(
    "Runtime.evaluate",
    {
      expression: "JSON.stringify(globalThis.__scanResults || [])",
      returnByValue: true,
    },
    swSession
  );
  const value = evaluated.result?.value;
  if (typeof value !== "string") return [];
  return JSON.parse(value);
}

function listenerReachedScan(results) {
  return results.some((entry) => entry.pdfs !== null && entry.isPdfPage === false);
}

async function serviceWorkerSession(cdp, extensionId) {
  const deadline = Date.now() + 8000;
  while (Date.now() < deadline) {
    const targets = await cdp("Target.getTargets");
    const worker = (targets.targetInfos || []).find(
      (target) => target.type === "service_worker" && target.url.includes(extensionId)
    );
    if (worker) {
      const attached = await cdp("Target.attachToTarget", {
        targetId: worker.targetId,
        flatten: true,
      });
      await cdp("Runtime.enable", {}, attached.sessionId);
      return attached.sessionId;
    }
    await delay(50);
  }
  throw new Error("extension service worker did not start");
}

function firefoxHarnessDir() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "fg-firefox-harness-"));
  fs.copyFileSync(
    path.join(repoRoot, "FormGenome_Extension_Firefox", "content", "content.js"),
    path.join(dir, "content.js")
  );
  fs.writeFileSync(
    path.join(dir, "browser-shim.js"),
    "globalThis.browser = globalThis.chrome;\n"
  );
  fs.writeFileSync(
    path.join(dir, "background.js"),
    "chrome.runtime.getManifest();\n"
  );
  fs.writeFileSync(
    path.join(dir, "manifest.json"),
    JSON.stringify(
      {
        manifest_version: 3,
        name: EXTENSION_NAME,
        version: "1.2.0",
        background: { service_worker: "background.js" },
        content_scripts: [
          {
            matches: ["<all_urls>"],
            js: ["browser-shim.js"],
            run_at: "document_start",
          },
          {
            matches: ["<all_urls>"],
            js: ["content.js"],
            run_at: "document_idle",
          },
        ],
      },
      null,
      2
    )
  );
  return dir;
}

async function runScenario(label, extensionDir, pathname, limit) {
  const browser = launchChrome();
  let socket;
  try {
    const version = await waitForJson(`http://127.0.0.1:${browser.port}/json/version`);
    socket = await connectCdp(version.webSocketDebuggerUrl);
    const loaded = await socket.cdp("Extensions.loadUnpacked", { path: extensionDir });
    const swSession = await serviceWorkerSession(socket.cdp, loaded.id);
    const page = await openPage(socket.cdp, socket.events, pathname);
    if (limit > 0) {
      await dispatchScan(socket.cdp, swSession);
    }
    await delay(OBSERVE_MS);
    const counts = headCounts(socket.events, page.sessionId);
    const listenerResults = limit > 0 ? await scanResults(socket.cdp, swSession) : null;
    assert.equal(
      counts.controls,
      0,
      `${label}: HEAD requests escaped the form-keyword match (${formatCounts(counts)})`
    );
    assert.ok(
      counts.implicit <= limit,
      `${label}: ${formatCounts(counts)}; limit is ${limit}`
    );
    if (limit > 0) {
      assert.ok(
        listenerResults && listenerReachedScan(listenerResults),
        `${label}: SCAN_FOR_PDFS did not reach findPdfLinks (${JSON.stringify(listenerResults)})`
      );
    }
    await socket.cdp("Target.closeTarget", { targetId: page.targetId });
    return counts;
  } finally {
    if (socket) socket.ws.close();
    await browser.close();
  }
}

function packageName(dir) {
  return dir === "." ? "root package" : dir;
}

for (const dir of PACKAGES) {
  const name = packageName(dir);
  const extensionDir = path.resolve(repoRoot, dir);
  test(`${name} does not HEAD every form link on visit`, { timeout: 60000 }, () =>
    withChrome(() => runScenario(`${name} visit`, extensionDir, "/visit", 0))
  );
  test(`${name} caps HEAD requests for one SCAN_FOR_PDFS round`, { timeout: 60000 }, () =>
    withChrome(() =>
      runScenario(`${name} explicit scan`, extensionDir, "/explicit", MAX_EXPLICIT_HEAD_REQUESTS)
    )
  );
}

const firefoxDir = firefoxHarnessDir();
test("FormGenome_Extension_Firefox does not HEAD every form link on visit", { timeout: 60000 }, () =>
  withChrome(() => runScenario("Firefox visit", firefoxDir, "/visit", 0))
);
test("FormGenome_Extension_Firefox caps HEAD requests for one SCAN_FOR_PDFS round", { timeout: 60000 }, () =>
  withChrome(() =>
    runScenario("Firefox explicit scan", firefoxDir, "/explicit", MAX_EXPLICIT_HEAD_REQUESTS)
  )
);

test.after(() => {
  sameServer.close();
  crossServer.close();
  fs.rmSync(firefoxDir, { recursive: true, force: true });
});
