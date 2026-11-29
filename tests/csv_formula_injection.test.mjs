/**
 * Spec for spreadsheet formula injection in analysis CSV exports.
 *
 * These tests fail while a stored analysis field that starts with =, +, -, @,
 * tab, or carriage return is written as a formula cell. They pass when every
 * such cell is prefixed with a single quote before comma quoting, and the
 * original text is otherwise unchanged.
 *
 * Run:
 *   python3 -m pip install -r tests/requirements.txt
 *   npm install --prefix tests
 *   node --test tests/csv_formula_injection.test.mjs
 */

import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test, { before } from 'node:test';
import { JSDOM } from 'jsdom';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const HARNESS = path.join(REPO, 'tests', 'csv_formula_injection_harness.py');

const PEEK_MALICIOUS = 'https://attacker.example/landing/application';
const PEEK_BENIGN = 'https://attacker.example/landing/benefits';
const UPLOAD_MALICIOUS = 'https://attacker.example/files/application.pdf';

const FORMULA_PREFIX = /^[=+\-@\t\r]/;

let built;

before(() => {
  built = runPython(['analyze']);
  for (const [key, value] of Object.entries({
    ...built.pdfFormulas,
    ...built.modelJsonFormulas,
  })) {
    assert.equal(
      built.malicious[key],
      value,
      `analyze_pdf_file did not pass ${key} through unchanged`,
    );
  }
  assert.equal(built.malicious.success, true);
  assert.equal(built.malicious.error, undefined);
  assert.equal(built.benign.title, built.benignTitle);
});

function runPython(args, input) {
  const result = spawnSync('python3', [HARNESS, ...args], {
    cwd: REPO,
    env: {
      ...process.env,
      PYTHONPATH: path.join(REPO, 'form-genome-structured-cloudrun'),
    },
    input,
    encoding: 'utf8',
    maxBuffer: 16 * 1024 * 1024,
  });
  if (result.status !== 0) {
    throw new Error(result.stderr || result.stdout || 'python harness failed');
  }
  return JSON.parse(result.stdout);
}

function parseCsv(text) {
  const rows = [];
  let row = [];
  let cell = '';
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const char = text[i];
    if (quoted) {
      if (char === '"') {
        if (text[i + 1] === '"') {
          cell += '"';
          i += 1;
        } else {
          quoted = false;
        }
      } else {
        cell += char;
      }
      continue;
    }
    if (char === '"') {
      quoted = true;
    } else if (char === ',') {
      row.push(cell);
      cell = '';
    } else if (char === '\n') {
      row.push(cell);
      rows.push(row);
      row = [];
      cell = '';
    } else {
      cell += char;
    }
  }
  if (cell.length > 0 || row.length > 0) {
    row.push(cell);
    rows.push(row);
  }
  return rows;
}

function assertNeutralized(csv, requiredOriginals, benignExact) {
  const cells = parseCsv(csv).flat();
  for (const cell of cells) {
    assert.equal(
      FORMULA_PREFIX.test(cell),
      false,
      `exported cell is still a formula: ${JSON.stringify(cell)}`,
    );
  }
  for (const original of requiredOriginals) {
    assert.ok(
      cells.includes(`'${original}`),
      `expected a leading quote before ${JSON.stringify(original)}; cells=${JSON.stringify(cells)}`,
    );
  }
  for (const exact of benignExact) {
    assert.ok(
      cells.includes(exact),
      `benign value ${JSON.stringify(exact)} was changed; cells=${JSON.stringify(cells)}`,
    );
  }
  assert.equal(csv.includes('SHOULD_NOT_EXPORT'), false);
}

function extensionRoot(htmlPath) {
  const parts = htmlPath.split(path.sep);
  if (parts[0] === 'popup' || parts[0] === 'dashboard' || parts[0] === 'services') {
    return REPO;
  }
  return path.join(REPO, parts[0]);
}

function loadPage(htmlPath, storage, fetchImpl) {
  const absoluteHtml = path.join(REPO, htmlPath);
  const html = fs.readFileSync(absoluteHtml, 'utf8');
  const dom = new JSDOM(html, {
    url: `http://extension.local/${htmlPath}`,
    runScripts: 'outside-only',
    pretendToBeVisual: true,
  });
  const { window } = dom;
  const downloads = [];
  window.URL.createObjectURL = (blob) => {
    downloads.push(blob);
    return 'blob:captured';
  };
  window.URL.revokeObjectURL = () => {};
  window.alert = () => {};
  window.confirm = () => false;
  window.HTMLElement.prototype.scrollIntoView = () => {};
  const NativeBlob = window.Blob;
  window.Blob = function Blob(parts, options) {
    const blob = new NativeBlob(parts, options);
    blob._parts = parts;
    return blob;
  };
  window.fetch = (url, options) => fetchImpl(url, options, window);
  const chrome = {
    storage: {
      local: {
        get(key, callback) {
          let value;
          if (key == null) value = { ...storage };
          else if (typeof key === 'string') value = { [key]: storage[key] };
          else value = {};
          if (typeof callback === 'function') {
            callback(value);
            return undefined;
          }
          return Promise.resolve(value);
        },
        set(obj, callback) {
          Object.assign(storage, obj);
          if (typeof callback === 'function') callback();
          return Promise.resolve();
        },
        clear() {
          for (const key of Object.keys(storage)) delete storage[key];
          return Promise.resolve();
        },
        remove() {
          return Promise.resolve();
        },
      },
      sync: {
        get() {
          return Promise.resolve({});
        },
        set() {
          return Promise.resolve();
        },
      },
      onChanged: { addListener() {} },
    },
    tabs: {
      query: async () => [{ id: 1, url: UPLOAD_MALICIOUS }],
      sendMessage: async () => ({ pdfs: [] }),
      create() {},
    },
    runtime: {
      getURL: (item) => item,
      lastError: null,
      sendMessage() {
        return Promise.resolve();
      },
      onMessage: { addListener() {} },
    },
    downloads: {
      download(_options, callback) {
        if (callback) callback(1);
      },
    },
    action: { setBadgeText() {}, setBadgeBackgroundColor() {} },
  };
  window.chrome = chrome;
  window.browser = chrome;
  const root = extensionRoot(htmlPath);
  const scriptSources = [...html.matchAll(/<script\s+src="([^"]+)"><\/script>/g)].map(
    (match) => match[1],
  );
  // One classic script, matching a page where later files see CONFIG and
  // API_BASE_URL. Separate evals in this runtime do not share those bindings.
  const source = scriptSources
    .map((item) => fs.readFileSync(path.resolve(path.dirname(absoluteHtml), item), 'utf8'))
    .join('\n;\n');
  window.eval(source);
  return { window, downloads, root };
}

async function readDownload(downloads) {
  assert.equal(downloads.length, 1, 'export did not produce a CSV download');
  const blob = downloads[0];
  if (Array.isArray(blob._parts)) {
    return blob._parts.map((part) => (typeof part === 'string' ? part : '')).join('');
  }
  if (typeof blob.text === 'function') return blob.text();
  const buffer = await blob.arrayBuffer();
  return new TextDecoder().decode(buffer);
}

function analysisFetch(url, options = {}, owner) {
  const address = String(url);
  if (address.includes('/api/analyze/upload')) {
    let sourceUrl = '';
    if (typeof options.body === 'string') {
      sourceUrl = JSON.parse(options.body).url;
    } else if (options.body && typeof options.body.get === 'function') {
      sourceUrl = options.body.get('url');
    }
    const results = sourceUrl === PEEK_BENIGN ? built.benign : built.malicious;
    return Promise.resolve({
      ok: true,
      statusText: 'OK',
      json: async () => ({ success: true, results }),
    });
  }
  const BlobCtor = owner?.Blob ?? Blob;
  return Promise.resolve({
    ok: true,
    statusText: 'OK',
    blob: async () => new BlobCtor(['pdf']),
    json: async () => ({}),
  });
}

async function storeAnalyses(htmlPath) {
  const storage = {
    analysis_error: { error: '=SHOULD_NOT_EXPORT' },
  };
  const { window } = loadPage(htmlPath, storage, analysisFetch);
  await window.handleSingleAnalysisFromUrl(PEEK_MALICIOUS);
  await window.handleSingleAnalysisFromUrl(PEEK_BENIGN);
  await window.handleSingleAnalysis();
  return storage;
}

function popupHtmlPaths() {
  return fs
    .readdirSync(REPO, { withFileTypes: true })
    .flatMap((entry) => {
      if (entry.isDirectory() && entry.name !== 'tests' && entry.name !== 'node_modules') {
        const candidate = path.join(entry.name, 'popup', 'popup.js');
        return fs.existsSync(path.join(REPO, candidate)) ? [candidate] : [];
      }
      return [];
    })
    .concat(['popup/popup.js'])
    .filter((relative) =>
      fs.readFileSync(path.join(REPO, relative), 'utf8').includes('return data.results || data'),
    )
    .map((relative) => relative.replace(/popup\.js$/, 'popup.html'));
}

function relaxedDashboardHtmlPaths() {
  return popupHtmlPaths()
    .map((html) => path.join(path.dirname(path.dirname(html)), 'dashboard', 'dashboard.js'))
    .filter((relative) => fs.existsSync(path.join(REPO, relative)))
    .filter((relative) => {
      const source = fs.readFileSync(path.join(REPO, relative), 'utf8');
      const filter = source.match(/key\.startsWith\('analysis_'\)[^\n]+/);
      return filter && !filter[0].includes('value.ok');
    })
    .map((relative) => relative.replace(/dashboard\.js$/, 'dashboard.html'));
}

function teamDashboardHtmlPaths() {
  const found = [];
  const walk = (directory, prefix) => {
    for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
      if (entry.name === 'node_modules' || entry.name === 'tests' || entry.name.startsWith('.')) {
        continue;
      }
      const full = path.join(directory, entry.name);
      const relative = prefix ? path.join(prefix, entry.name) : entry.name;
      if (entry.isDirectory()) {
        if (entry.name === 'Deployment') continue;
        walk(full, relative);
      } else if (entry.name === 'team-dashboard.html') {
        found.push(relative);
      }
    }
  };
  walk(REPO, '');
  return found;
}

const dashboardFormulas = () => [
  built.pdfFormulas.title,
  built.pdfFormulas.form_purpose,
  built.pdfFormulas.action_type,
  built.pdfFormulas.payment_amount,
  built.pdfFormulas.industry_vertical,
  built.modelJsonFormulas.industry_subvertical,
  built.modelJsonFormulas.estimated_signer_time,
];

const teamFormulas = () => dashboardFormulas().filter((value) => value !== built.pdfFormulas.title);

test('shared dashboard export neutralizes formula fields from stored analyses', async () => {
  const storage = await storeAnalyses('extracted_chrome_share/popup/popup.html');
  const { window, downloads } = loadPage(
    'extracted_chrome_share/dashboard/dashboard.html',
    storage,
    analysisFetch,
  );
  window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
  await waitFor(() => window.document.querySelectorAll('#formsTableBody tr').length >= 2);
  window.exportAllToCSV();
  const csv = await readDownload(downloads);
  assertNeutralized(csv, dashboardFormulas(), [built.benignTitle, built.benignPurpose]);
});

test('each popup CSV export neutralizes the same stored service fields', async () => {
  const failures = [];
  for (const htmlPath of popupHtmlPaths()) {
    try {
      const storage = await storeAnalyses(htmlPath);
      const { window, downloads } = loadPage(htmlPath, storage, analysisFetch);
      const pdfs = [PEEK_MALICIOUS, PEEK_BENIGN, UPLOAD_MALICIOUS].map((url) => ({
        url,
        text: 'Application form',
        language_count: 1,
        action: 'analyze',
      }));
      window.generateCSVReport(storage, pdfs);
      const csv = await readDownload(downloads);
      assertNeutralized(csv, dashboardFormulas(), [built.benignTitle, built.benignPurpose]);
    } catch (error) {
      failures.push(`${htmlPath}: ${error.message}`);
    }
  }
  assert.equal(failures.length, 0, failures.join('\n\n'));
});

test('relaxed local dashboards neutralizes formula fields', async () => {
  const paths = relaxedDashboardHtmlPaths().filter(
    (htmlPath) => htmlPath !== 'extracted_chrome_share/dashboard/dashboard.html',
  );
  assert.ok(paths.length > 0, 'expected the Clean dashboard copy to export without an ok flag');
  for (const htmlPath of paths) {
    const storage = await storeAnalyses(htmlPath.replace('dashboard/dashboard.html', 'popup/popup.html'));
    const { window, downloads } = loadPage(htmlPath, storage, analysisFetch);
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    await waitFor(() => window.document.querySelectorAll('#formsTableBody tr').length >= 2);
    window.exportAllToCSV();
    const csv = await readDownload(downloads);
    assertNeutralized(csv, dashboardFormulas(), [built.benignTitle]);
  }
});

test('team dashboard exports neutralizes fields forwarded by sync', async () => {
  const storage = await storeAnalyses('extracted_chrome_share/popup/popup.html');
  const captured = [];
  const { window } = loadPage(
    'extracted_chrome_share/dashboard/dashboard.html',
    storage,
    async (url, options = {}) => {
      const address = String(url);
      if (address.includes('/api/team/sync')) {
        captured.push(JSON.parse(options.body));
        return { ok: true, json: async () => ({ ok: true }) };
      }
      return analysisFetch(url, options);
    },
  );
  const syncPath = path.join(REPO, 'extracted_chrome_share/services/sync.js');
  window.eval(
    `${fs.readFileSync(path.join(REPO, 'extracted_chrome_share/config.js'), 'utf8')}\n;\n${fs.readFileSync(syncPath, 'utf8')}`,
  );
  await window.syncAnalysisResults();
  assert.ok(captured.length >= 2, 'sync did not post stored analyses');
  const postedPurposes = captured.map((item) => item.form_data.form_purpose);
  assert.ok(postedPurposes.includes(built.pdfFormulas.form_purpose));
  assert.ok(captured.some((item) => item.form_data.action_type === built.pdfFormulas.action_type));
  assert.ok(captured.some((item) => item.form_data.payment_amount === built.pdfFormulas.payment_amount));

  const forms = runPython(['team'], JSON.stringify(captured));
  const purposes = forms.map((form) => form.form_purpose);
  assert.ok(purposes.includes(built.pdfFormulas.form_purpose));
  assert.equal(
    forms.some((form) => form.form_name === built.pdfFormulas.title),
    false,
  );

  const teamFetch = async (url) => {
    if (String(url).includes('/api/team/forms')) {
      return {
        ok: true,
        json: async () => ({ ok: true, success: true, forms }),
      };
    }
    return { ok: true, json: async () => ({}) };
  };

  const failures = [];
  for (const htmlPath of teamDashboardHtmlPaths()) {
    try {
      const { window: teamWindow, downloads } = loadPage(htmlPath, {}, teamFetch);
      teamWindow.document.dispatchEvent(new teamWindow.Event('DOMContentLoaded'));
      await waitFor(
        () => teamWindow.document.querySelectorAll('#formsTableBody tr').length >= forms.length,
      );
      teamWindow.exportAllToCSV();
      const csv = await readDownload(downloads);
      assertNeutralized(csv, teamFormulas(), [built.benignPurpose, 'Untitled']);
    } catch (error) {
      failures.push(`${htmlPath}: ${error.message}`);
    }
  }
  assert.equal(failures.length, 0, failures.join('\n\n'));
});

function waitFor(predicate) {
  const started = Date.now();
  return new Promise((resolve, reject) => {
    const tick = () => {
      try {
        if (predicate()) {
          resolve();
          return;
        }
      } catch (error) {
        reject(error);
        return;
      }
      if (Date.now() - started > 5000) {
        reject(new Error('timed out waiting for the dashboard to render stored analyses'));
        return;
      }
      setTimeout(tick, 20);
    };
    tick();
  });
}
