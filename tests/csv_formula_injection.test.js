/**
 * The analysis API response is stored by the real popup, then exported by the
 * real popup CSV action and by every My Dashboard that loads that stored record.
 *
 * A cell is formula-active when its value, after CSV parsing, starts with
 * = + - @ tab or carriage return. Quoting a comma is not neutralization:
 * spreadsheet programs still evaluate a quoted cell whose text starts with =.
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..');
const fixture = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const FORM_URL = fixture.form_url;
const HTTP_BODY = fixture.http_body;
const FIELDS = fixture.fields;

const POPUP_DIRS = [
  'popup',
  'FormGenome_Extension_Batch_Fix/popup',
  'FormGenome_Extension_Clean/popup',
  'extracted_chrome_share/popup',
  'FormGenome_Extension_Normalization_Fix/popup',
  'FormGenome_Extension_Data_Fix/popup',
  'FormGenome_Extension_Final_Debug/popup',
  'FormGenome_Extension_Final_Fixed/popup',
];

// These dashboards load every analysis record that has no error, which is the
// shape the popup stores. Copies that also require value.ok never receive this
// API result, so they are not exercised here.
const DASHBOARD_FILES = [
  'FormGenome_Extension_Clean/dashboard/dashboard.js',
  'extracted_chrome_share/dashboard/dashboard.js',
  'FormGenome_Extension_Firefox/dashboard/dashboard.js',
];

function parseCsv(text) {
  const rows = [];
  let row = [];
  let cell = '';
  let quoted = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          cell += '"';
          i++;
        } else {
          quoted = false;
        }
      } else {
        cell += ch;
      }
    } else if (ch === '"') {
      quoted = true;
    } else if (ch === ',') {
      row.push(cell);
      cell = '';
    } else if (ch === '\n') {
      row.push(cell);
      rows.push(row);
      row = [];
      cell = '';
    } else if (ch !== '\r') {
      cell += ch;
    }
  }
  if (cell.length || row.length) {
    row.push(cell);
    rows.push(row);
  }
  return rows;
}

function formulaActive(value) {
  return typeof value === 'string' && /^[=+\-@\t\r]/.test(value);
}

function assertFormulaCellsNeutralized(label, csv) {
  assert.ok(csv, `${label} did not write a CSV`);
  const rows = parseCsv(csv).filter((row) => row.some((cell) => cell !== ''));
  assert.ok(rows.length >= 2, `${label} did not export the analyzed form:\n${csv}`);
  const body = rows.slice(1).map((row) => row.join('\n')).join('\n');
  for (const value of Object.values(FIELDS)) {
    assert.ok(
      body.includes(value),
      `${label} dropped the analyzed field ${JSON.stringify(value)} from the CSV:\n${csv}`
    );
  }
  const active = [];
  for (const row of rows.slice(1)) {
    for (const cell of row) {
      if (formulaActive(cell)) active.push(cell);
    }
  }
  assert.deepStrictEqual(
    active,
    [],
    `${label} wrote formula-active cells: ${active.map((cell) => JSON.stringify(cell)).join(', ')}`
  );
}

function makeElement() {
  const listeners = {};
  const element = {
    className: '',
    classList: {
      add() {},
      remove() {},
      toggle() {},
      contains() {
        return false;
      },
    },
    style: {},
    textContent: '',
    value: '',
    dataset: {},
    children: [],
    href: '',
    download: '',
    id: '',
    checked: false,
    indeterminate: false,
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    removeChild() {},
    setAttribute() {},
    addEventListener(type, fn) {
      (listeners[type] || (listeners[type] = [])).push(fn);
    },
    click() {
      for (const fn of listeners.click || []) {
        fn({ target: element, currentTarget: element, stopPropagation() {} });
      }
    },
    querySelector() {
      return makeElement();
    },
    querySelectorAll() {
      return [];
    },
  };
  Object.defineProperty(element, 'innerHTML', {
    configurable: true,
    enumerable: true,
    get() {
      return '';
    },
    set() {},
  });
  return element;
}

function createSandbox(storage, downloads) {
  const elements = new Map();
  const domReady = [];
  const blobs = new Map();
  let blobSeq = 0;
  const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    alert() {},
    confirm() {
      return false;
    },
    Blob: class Blob {
      constructor(parts, options) {
        this.content = parts.map((part) => (typeof part === 'string' ? part : String(part))).join('');
        this.size = this.content.length;
        this.type = options && options.type;
      }
    },
    URL: {
      createObjectURL(blob) {
        const id = `blob:${++blobSeq}`;
        blobs.set(id, blob.content);
        return id;
      },
      revokeObjectURL() {},
    },
    fetch: async () => ({
      ok: true,
      statusText: 'OK',
      json: async () => HTTP_BODY,
      blob: async () => {
        throw new Error('this test uses the URL analysis response, not a second download');
      },
    }),
    document: {
      addEventListener(type, fn) {
        if (type === 'DOMContentLoaded') domReady.push(fn);
      },
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, makeElement());
        return elements.get(id);
      },
      querySelectorAll() {
        return [];
      },
      querySelector() {
        return makeElement();
      },
      createElement(tag) {
        const element = makeElement();
        if (tag === 'a') {
          element.click = function clickAnchor() {
            downloads.push({
              filename: element.download,
              content: blobs.get(element.href) || '',
            });
          };
        }
        return element;
      },
      body: makeElement(),
    },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  const chrome = {
    storage: {
      local: {
        async get(key) {
          if (key == null) return { ...storage };
          if (typeof key === 'string') return { [key]: storage[key] };
          const out = {};
          for (const name of key) out[name] = storage[name];
          return out;
        },
        async set(items) {
          Object.assign(storage, items);
        },
        async remove() {},
      },
    },
    tabs: {
      async query() {
        return [{ id: 1, url: FORM_URL }];
      },
      async sendMessage() {
        return {
          pdfs: [{ url: FORM_URL, text: 'Application', language_count: 1, action: 'peek' }],
        };
      },
      create() {},
    },
    runtime: {
      lastError: null,
      getURL(file) {
        return `chrome-extension://test/${file}`;
      },
      // Clean's peek asks the background page to fetch HTML first. A failed
      // client fetch is the product's own fallback into analyzePdf(url, true).
      async sendMessage() {
        return { success: false, error: 'client fetch unavailable' };
      },
    },
    downloads: {
      download(options, callback) {
        downloads.push({
          filename: options.filename,
          content: blobs.get(options.url) || '',
        });
        if (callback) callback(1);
      },
    },
  };
  sandbox.chrome = chrome;
  sandbox.browser = chrome;
  sandbox.__domReady = domReady;
  sandbox.__elements = elements;
  return sandbox;
}

function runScripts(sandbox, files) {
  const context = vm.createContext(sandbox);
  for (const file of files) {
    const source = fs.readFileSync(path.join(ROOT, file), 'utf8');
    vm.runInContext(source, context, { filename: file });
  }
  return context;
}

async function exportPopupCsv(popupDir) {
  const storage = {};
  const downloads = [];
  const sandbox = createSandbox(storage, downloads);
  const extensionDir = path.dirname(popupDir);
  runScripts(sandbox, [
    path.join(extensionDir, 'config.js'),
    `${popupDir}/popup.js`,
    `${popupDir}/reportGenerator.js`,
  ]);
  for (const fn of sandbox.__domReady) await fn();
  await sandbox.handleSingleAnalysisFromUrl(FORM_URL);
  sandbox.__elements.get('generateCSV').click();
  const csv = downloads.filter((item) => String(item.filename || '').endsWith('.csv')).pop();
  return { csv: csv && csv.content, storage };
}

async function exportDashboardCsv(dashboardFile, storage) {
  const downloads = [];
  const sandbox = createSandbox({ ...storage }, downloads);
  runScripts(sandbox, [dashboardFile]);
  for (const fn of sandbox.__domReady) await fn();
  sandbox.exportAllToCSV();
  const csv = downloads.filter((item) => String(item.filename || '').endsWith('.csv')).pop();
  return csv && csv.content;
}

async function main() {
  const failures = [];
  let stored = null;
  for (const popupDir of POPUP_DIRS) {
    const label = `${popupDir} CSV export`;
    try {
      const result = await exportPopupCsv(popupDir);
      if (!stored) stored = result.storage;
      assertFormulaCellsNeutralized(label, result.csv);
      console.log(`PASS ${label}`);
    } catch (error) {
      failures.push(`${label}: ${error.message}`);
      console.error(`FAIL ${label}: ${error.message}`);
    }
  }

  assert.ok(stored, 'popup storage was never written');
  const analysisKeys = Object.keys(stored).filter((key) => key.startsWith('analysis_'));
  assert.strictEqual(analysisKeys.length, 1);
  const saved = stored[analysisKeys[0]];
  for (const [key, value] of Object.entries(FIELDS)) {
    const savedValue = key === 'title' ? saved.title : saved[key];
    assert.strictEqual(savedValue, value, `stored ${key} changed`);
  }

  for (const dashboardFile of DASHBOARD_FILES) {
    const label = `${dashboardFile} export-all CSV`;
    try {
      const csv = await exportDashboardCsv(dashboardFile, stored);
      assertFormulaCellsNeutralized(label, csv);
      console.log(`PASS ${label}`);
    } catch (error) {
      failures.push(`${label}: ${error.message}`);
      console.error(`FAIL ${label}: ${error.message}`);
    }
  }

  if (failures.length) {
    console.error(`\n${failures.length} export(s) still write formula-active cells`);
    process.exit(1);
  }
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
