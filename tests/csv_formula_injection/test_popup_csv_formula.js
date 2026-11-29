/**
 * CSV formula injection through analyzed form fields.
 *
 * Run from the repository root:
 *   node tests/csv_formula_injection/test_popup_csv_formula.js
 *
 * The test fails while analysis strings that start with =, +, -, @, tab, or
 * carriage return are written into the downloaded CSV as formula cells. It
 * passes when those cells are the original text prefixed with one single
 * quote, which is what a spreadsheet treats as text.
 *
 * Team dashboard exports are not exercised. Their sync path keeps only cached
 * records with .ok, and the upload handler returns success rather than ok.
 * Personal dashboards with that same .ok filter are skipped at runtime.
 * The Firefox popup calls hashUrl, which its popup.js never defines, so that
 * Generate CSV click throws before a file is written and is not asserted.
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { spawnSync } = require('child_process');

const REPO = path.resolve(__dirname, '../..');
const DANGEROUS = new Set(['=', '+', '-', '@', '\t', '\r']);

const ATTACKER_URL = 'https://attacker.example/forms/member.pdf';
const OTHER_URL = 'https://attacker.example/forms/other.pdf';

const POPUP_COLUMNS = {
  'Form Name': 'title',
  'Entity Name': 'entity',
  'Action Type': 'action_type',
  'Payment Amount': 'payment_amount',
  'Form Purpose': 'form_purpose',
  'Industry Vertical': 'industry_vertical',
  'Industry Subvertical': 'industry_subvertical',
  'Estimated Signer Time': 'estimated_signer_time',
  'Estimated Processing Time': 'estimated_processing_time',
};

const DASHBOARD_COLUMNS = {
  'Form Name': 'title',
  'Entity Name': 'entity',
  'Entity': 'entity',
  'Action Type': 'action_type',
  'Payment Amount': 'payment_amount',
  'Payment Amt': 'payment_amount',
  'Form Purpose': 'form_purpose',
  'Purpose': 'form_purpose',
  'Industry Vertical': 'industry_vertical',
  'Vertical': 'industry_vertical',
  'Industry Subvertical': 'industry_subvertical',
  'Subvertical': 'industry_subvertical',
  'Estimated Signer Time': 'estimated_signer_time',
  'Signer Time': 'estimated_signer_time',
  'Estimated Processing Time': 'estimated_processing_time',
  'Proc Time': 'estimated_processing_time',
};

function parseCsv(text) {
  const rows = [];
  let row = [];
  let field = '';
  let inQuotes = false;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (inQuotes) {
      if (c === '"') {
        if (text[i + 1] === '"') {
          field += '"';
          i++;
        } else {
          inQuotes = false;
        }
      } else {
        field += c;
      }
      continue;
    }
    if (c === '"') {
      inQuotes = true;
    } else if (c === ',') {
      row.push(field);
      field = '';
    } else if (c === '\n') {
      row.push(field);
      rows.push(row);
      row = [];
      field = '';
    } else if (c === '\r' && text[i + 1] === '\n') {
      continue;
    } else {
      field += c;
    }
  }
  if (field.length || row.length) {
    row.push(field);
    rows.push(row);
  }
  return rows;
}

function assertParser() {
  const cases = [
    ['a,b\n1,2\n', [['a', 'b'], ['1', '2']]],
    ['"=1+1,2",x\n', [['=1+1,2', 'x']]],
    [
      '"=HYPERLINK(""http://evil.example/a"",""x"")",y\n',
      [['=HYPERLINK("http://evil.example/a","x")', 'y']],
    ],
  ];
  for (const [input, expected] of cases) {
    const got = parseCsv(input);
    if (JSON.stringify(got) !== JSON.stringify(expected)) {
      throw new Error('CSV parser self-check failed for ' + JSON.stringify(input));
    }
  }
}

function walk(dir, acc) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === '.git' || entry.name === 'node_modules' || entry.name === 'tests') continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      walk(full, acc);
    } else if (entry.name === 'reportGenerator.js' && full.includes(`${path.sep}popup${path.sep}`)) {
      acc.popup.push(full);
    } else if (entry.name === 'dashboard.js' && full.includes(`${path.sep}dashboard${path.sep}`)) {
      acc.dashboard.push(full);
    }
  }
  return acc;
}

function extractFunction(source, name) {
  const token = 'function ' + name;
  const start = source.indexOf(token);
  if (start < 0) throw new Error('missing ' + name);
  const brace = source.indexOf('{', start);
  let depth = 0;
  for (let i = brace; i < source.length; i++) {
    if (source[i] === '{') depth++;
    else if (source[i] === '}') {
      depth--;
      if (depth === 0) return source.slice(start, i + 1);
    }
  }
  throw new Error('unclosed ' + name);
}

function makeSandbox(storage) {
  const downloads = [];
  const blobMap = new Map();
  class Blob {
    constructor(parts) {
      this.content = parts.map((part) => String(part)).join('');
      this.size = this.content.length;
    }
  }
  const URL = {
    createObjectURL(blob) {
      const id = 'blob:' + blobMap.size;
      blobMap.set(id, blob.content);
      return id;
    },
    revokeObjectURL() {},
  };
  function capture(filename, href) {
    downloads.push({ filename, content: blobMap.get(href) });
  }
  const chrome = {
    downloads: {
      download(options, callback) {
        capture(options.filename, options.url);
        if (callback) callback(1);
      },
    },
    runtime: { lastError: null },
    storage: {
      local: {
        get(key) {
          if (key == null) return Promise.resolve(storage);
          if (typeof key === 'string') {
            return Promise.resolve({ [key]: storage[key] });
          }
          return Promise.resolve(storage);
        },
        set() {
          return Promise.resolve();
        },
        remove() {
          return Promise.resolve();
        },
      },
    },
    tabs: { create() {} },
  };
  function element() {
    return {
      value: '',
      style: {},
      dataset: {},
      className: '',
      textContent: '',
      classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      addEventListener() {},
      appendChild() {},
      set innerHTML(_value) {},
      get innerHTML() { return ''; },
    };
  }
  const document = {
    addEventListener() {},
    body: {
      appendChild() {},
      removeChild() {},
    },
    getElementById() { return element(); },
    querySelectorAll() { return []; },
    querySelector() { return element(); },
    createElement(tag) {
      if (tag === 'a') {
        return {
          href: '',
          download: '',
          style: {},
          dataset: {},
          click() { capture(this.download, this.href); },
        };
      }
      return element();
    },
  };
  const context = vm.createContext({
    console,
    Blob,
    URL,
    chrome,
    browser: chrome,
    document,
    window: {},
    alert() {},
    setTimeout,
    clearTimeout,
    Date,
    Promise,
    Math,
    JSON,
    Object,
    Array,
    String,
    Number,
    Boolean,
    parseInt,
    parseFloat,
  });
  return { context, downloads };
}

function originalFor(field, envelope) {
  if (Object.prototype.hasOwnProperty.call(envelope.pdf_payloads, field)) {
    return envelope.pdf_payloads[field];
  }
  return envelope.model_control_fields[field];
}

function assertNeutral(cell, original, label, failures) {
  if (typeof cell !== 'string') {
    failures.push(label + ' is missing');
    return;
  }
  if (DANGEROUS.has(cell[0])) {
    failures.push(
      'VULNERABLE ' + label + ' is a spreadsheet formula: ' + JSON.stringify(cell)
    );
    return;
  }
  if (cell !== "'" + original) {
    failures.push(
      label + ' is not the original text with a leading single quote: ' + JSON.stringify(cell)
    );
  }
}

function rowByHeader(parsed) {
  const headers = parsed[0];
  return function find(row) {
    const out = {};
    headers.forEach((header, index) => {
      out[header] = row[index];
    });
    return out;
  };
}

function runPopup(file, result, envelope, failures, notes) {
  const source = fs.readFileSync(file, 'utf8');
  const popupJs = path.join(path.dirname(file), 'popup.js');
  const popupSource = fs.readFileSync(popupJs, 'utf8');
  const { context, downloads } = makeSandbox({});
  vm.runInContext(source, context, { filename: file });
  if (popupSource.includes('function hashUrl')) {
    vm.runInContext(extractFunction(popupSource, 'hashUrl'), context, { filename: popupJs });
  } else {
    notes.push(
      path.relative(REPO, file) +
        ' calls hashUrl, but ' +
        path.relative(REPO, popupJs) +
        ' never defines it, so Generate CSV throws before writing a file'
    );
    return;
  }
  vm.runInContext(
    `
      var attackerResult = ${JSON.stringify(result)};
      attackerResult._cached_at = Date.now();
      var otherResult = {
        success: true,
        title: 'Other Form',
        entity: 'OtherAnalyzedEntity',
        complexity_score: 10,
        confidence_tier: 'High',
        action_type: 'Disclosure (No Signature)',
        payment_amount: '25',
        form_purpose: 'Hello, world',
        industry_vertical: 'Government',
        industry_subvertical: 'Licensing',
        estimated_signer_time: 5,
        estimated_processing_time: 2
      };
      var analysisCache = {};
      analysisCache['analysis_' + hashUrl(${JSON.stringify(ATTACKER_URL)})] = attackerResult;
      analysisCache['analysis_' + hashUrl(${JSON.stringify(OTHER_URL)})] = otherResult;
      var currentPdfs = [
        { url: ${JSON.stringify(ATTACKER_URL)}, text: 'Member application', language_count: 1 },
        { url: ${JSON.stringify(OTHER_URL)}, text: 'Other form', language_count: 1 }
      ];
      generateCSVReport(analysisCache, currentPdfs);
    `,
    context
  );
  const rel = path.relative(REPO, file);
  if (downloads.length !== 1 || !downloads[0].content) {
    failures.push(rel + ' did not download a CSV');
    return;
  }
  const parsed = parseCsv(downloads[0].content);
  if (parsed.length < 3) {
    failures.push(rel + ' CSV did not contain both analyzed forms');
    return;
  }
  const asObject = rowByHeader(parsed);
  const attacker = asObject(parsed[1]);
  const other = asObject(parsed[2]);
  if (attacker['PDF URL'] !== ATTACKER_URL) {
    failures.push(rel + ' first data row is not the uploaded form');
    return;
  }
  for (const [header, field] of Object.entries(POPUP_COLUMNS)) {
    if (!Object.prototype.hasOwnProperty.call(attacker, header)) {
      failures.push(rel + ' is missing column ' + header);
      continue;
    }
    assertNeutral(attacker[header], originalFor(field, envelope), rel + ' ' + header, failures);
  }
  if (other['Form Name'] !== 'Other Form' || other['Entity Name'] !== 'OtherAnalyzedEntity') {
    failures.push(rel + ' changed a safe form name or entity: ' + JSON.stringify(other));
  }
  if (other['Form Purpose'] !== 'Hello, world') {
    failures.push(rel + ' broke ordinary comma quoting: ' + JSON.stringify(other['Form Purpose']));
  }
  if (attacker['Confidence Tier'] !== 'High') {
    failures.push(rel + ' changed a safe confidence tier');
  }
}

async function runDashboard(file, result, envelope, failures, notes) {
  const source = fs.readFileSync(file, 'utf8');
  const storage = {
    analysis_attacker: Object.assign({ _cached_at: Date.now() }, result),
    analysis_other: {
      success: true,
      title: 'Other Form',
      entity: 'OtherAnalyzedEntity',
      complexity_score: 10,
      _cached_at: Date.now() - 1000,
    },
  };
  const { context, downloads } = makeSandbox(storage);
  vm.runInContext(source, context, { filename: file });
  const loaded = await vm.runInContext(
    `
      (async () => {
        if (typeof COLUMNS !== 'undefined') {
          columnOrder = COLUMNS.map(c => c.key);
        }
        await loadAllForms();
        if (typeof filterAndRenderForms === 'function') {
          try { filterAndRenderForms(); } catch (e) { filteredForms = allForms.slice(); }
        } else {
          filteredForms = allForms.slice();
        }
        return allForms.map(form => ({
          title: form.title || '',
          form_name: form.form_name || '',
          payment_amount: form.payment_amount || '',
          action_type: form.action_type || ''
        }));
      })()
    `,
    context
  );
  const rel = path.relative(REPO, file);
  const reached = loaded.some((form) =>
    form.title === result.title ||
    form.form_name === result.title ||
    form.payment_amount === result.payment_amount ||
    form.action_type === result.action_type
  );
  if (!reached) {
    notes.push(rel + ' does not load this upload result, so its CSV export was not run');
    return;
  }
  vm.runInContext('exportAllToCSV()', context);
  if (downloads.length !== 1 || !downloads[0].content) {
    failures.push(rel + ' loaded the analysis but did not download a CSV');
    return;
  }
  const parsed = parseCsv(downloads[0].content);
  const headers = parsed[0] || [];
  const asObject = rowByHeader(parsed);
  const attacker = parsed.slice(1).map(asObject).find((row) =>
    Object.values(row).some((cell) =>
      cell === result.title ||
      cell === "'" + result.title ||
      cell === result.payment_amount ||
      cell === "'" + result.payment_amount ||
      cell === result.form_purpose ||
      cell === "'" + result.form_purpose
    )
  );
  if (!attacker) {
    failures.push(rel + ' CSV did not contain the uploaded form');
    return;
  }
  let checked = 0;
  for (const [header, field] of Object.entries(DASHBOARD_COLUMNS)) {
    if (!headers.includes(header)) continue;
    const cell = attacker[header];
    if (header === 'Entity' && cell === '' && result.entity_name == null) {
      continue;
    }
    assertNeutral(cell, originalFor(field, envelope), rel + ' ' + header, failures);
    checked++;
  }
  if (checked < 4) {
    failures.push(rel + ' did not export enough analysis fields to check (' + checked + ')');
  }
}

function loadUpload() {
  const script = path.join(__dirname, 'analyze_upload_fixture.py');
  const py = spawnSync('python3', [script], {
    encoding: 'utf8',
    cwd: path.join(REPO, 'form-genome-structured-cloudrun'),
  });
  if (py.status !== 0) {
    throw new Error(
      'analyze upload fixture failed\n' + (py.stdout || '') + '\n' + (py.stderr || '')
    );
  }
  const envelope = JSON.parse(py.stdout);
  const data = envelope.body;
  const result = data.results || data;
  return { envelope, result };
}

async function main() {
  assertParser();
  const { envelope, result } = loadUpload();
  const stages = (envelope.chat_calls || []).map((call) => call.stage);
  if (stages.join(',') !== 'scout,analyst') {
    throw new Error('upload did not run scout then analyst: ' + JSON.stringify(stages));
  }
  if (!result || result.success !== true || result.error) {
    throw new Error('upload result is not a successful analysis: ' + JSON.stringify(result));
  }
  for (const [field, original] of Object.entries(envelope.pdf_payloads)) {
    const returned = result[field];
    if (returned !== original && returned !== "'" + original) {
      throw new Error(
        'upload did not return PDF field ' + field + ': ' + JSON.stringify(returned)
      );
    }
  }
  for (const [field, original] of Object.entries(envelope.model_control_fields)) {
    const returned = result[field];
    if (returned !== original && returned !== "'" + original) {
      throw new Error(
        'upload did not return model field ' + field + ': ' + JSON.stringify(returned)
      );
    }
  }

  const files = walk(REPO, { popup: [], dashboard: [] });
  files.popup.sort();
  files.dashboard.sort();
  const failures = [];
  const notes = [];
  for (const file of files.popup) {
    try {
      runPopup(file, result, envelope, failures, notes);
    } catch (error) {
      failures.push(path.relative(REPO, file) + ' threw ' + error.stack);
    }
  }
  for (const file of files.dashboard) {
    try {
      await runDashboard(file, result, envelope, failures, notes);
    } catch (error) {
      failures.push(path.relative(REPO, file) + ' threw ' + error.stack);
    }
  }
  if (notes.length) {
    console.log(notes.join('\n'));
  }
  if (failures.length) {
    console.error(failures.join('\n'));
    process.exit(1);
  }
  console.log(
    'CSV formula cells are neutralized in ' +
      files.popup.length +
      ' popup exporters and the dashboard exporters that load this upload.'
  );
}

main().catch((error) => {
  console.error(error.stack || error.message);
  process.exit(1);
});
