/**
 * Spec for the CSV formula-injection fix.
 *
 * These assertions fail while a value that starts with =, +, -, @, tab, or
 * carriage return is written as a spreadsheet formula. They pass when each
 * such value is prefixed with a single quote before the existing comma and
 * quote wrapping.
 *
 * The analysis object is the JSON produced by test_analysis_passthrough.py
 * from the real upload route. Link text comes from running findPdfLinks.
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '../..');
const FIXTURE = process.argv[2];

const FORMULA_START = /^[=+\-@\t\r]/;

function hashUrl(url) {
  return Buffer.from(url).toString('hex');
}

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
          continue;
        }
        inQuotes = false;
        continue;
      }
      field += c;
      continue;
    }
    if (c === '"') {
      inQuotes = true;
      continue;
    }
    if (c === ',') {
      row.push(field);
      field = '';
      continue;
    }
    if (c === '\n') {
      row.push(field);
      rows.push(row);
      row = [];
      field = '';
      continue;
    }
    field += c;
  }
  if (field.length || row.length) {
    row.push(field);
    rows.push(row);
  }
  return rows;
}

function expectedCell(original) {
  if (original === null || original === undefined) return '';
  const value = String(original);
  if (value === '') return '';
  if (FORMULA_START.test(value)) return `'${value}`;
  return value;
}

function rowObject(csv) {
  const rows = parseCsv(csv).filter(row => row.length > 1 || row[0] !== '');
  const headers = rows[0];
  return rows.slice(1).map(row => {
    const record = {};
    headers.forEach((header, index) => {
      record[header] = row[index] === undefined ? '' : row[index];
    });
    return record;
  });
}

function loadScript(file, extra = {}) {
  const downloads = [];
  const blobs = new Map();
  let blobId = 0;
  const context = {
    console,
    alert(message) {
      throw new Error(`alert from ${path.relative(ROOT, file)}: ${message}`);
    },
    setTimeout(fn) {
      fn();
    },
    clearTimeout() {},
    hashUrl,
    fetch() {
      return Promise.resolve({
        ok: false,
        type: 'opaque',
        status: 0,
        headers: { get() { return null; } }
      });
    },
    AbortController: class AbortController {
      constructor() { this.signal = {}; }
      abort() {}
    },
    chrome: {
      downloads: {
        download(options, callback) {
          downloads.push(blobs.get(options.url));
          if (callback) callback(1);
        }
      },
      runtime: {
        lastError: null,
        sendMessage() {},
        onMessage: { addListener() {} }
      },
      storage: extra.storage || { local: { get() { return Promise.resolve({}); } } }
    },
    Blob: class Blob {
      constructor(parts) {
        this.content = parts.map(part => String(part)).join('');
        this.size = Buffer.byteLength(this.content);
      }
    },
    URL: {
      createObjectURL(blob) {
        const id = `blob:${++blobId}`;
        blobs.set(id, blob.content);
        return id;
      },
      revokeObjectURL() {}
    },
    document: extra.document || {
      body: { appendChild() {}, removeChild() {} },
      createElement() {
        const element = {
          href: '',
          download: '',
          style: {},
          dataset: {},
          click() {
            downloads.push(blobs.get(element.href));
          }
        };
        return element;
      }
    },
    window: extra.window || {},
    MutationObserver: class MutationObserver {
      observe() {}
    }
  };
  context.browser = context.chrome;
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(file, 'utf8'), context, { filename: file });
  return { context, downloads };
}

function reportGenerators() {
  const found = [];
  function walk(dir) {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      if (entry.name === 'node_modules' || entry.name === '.git') continue;
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.name === 'reportGenerator.js') found.push(full);
    }
  }
  walk(ROOT);
  found.sort();
  return found;
}

function contentScripts() {
  const found = [];
  function walk(dir) {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      if (entry.name === 'node_modules' || entry.name === '.git' || entry.name === 'Deployment') continue;
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.name === 'content.js' && full.includes(`${path.sep}content${path.sep}`)) found.push(full);
    }
  }
  walk(ROOT);
  found.sort();
  return found;
}

function exportCsv(file, cache, pdfs) {
  const { context, downloads } = loadScript(file);
  context.generateCSVReport(cache, pdfs);
  assert.strictEqual(downloads.length, 1, `${file} did not download one CSV`);
  assert.strictEqual(typeof downloads[0], 'string', `${file} downloaded an empty CSV`);
  return downloads[0];
}

function assertRow(record, expected, label) {
  for (const [column, original] of Object.entries(expected)) {
    assert.strictEqual(
      record[column],
      expectedCell(original),
      `${label} column ${column}: csv=${JSON.stringify(record[column])} original=${JSON.stringify(original)}`
    );
  }
}

async function copiedLinkText(file, href, text) {
  const anchors = [{ href, textContent: text, nextSibling: null }];
  const document = {
    readyState: 'loading',
    contentType: 'text/html',
    body: {},
    addEventListener() {},
    querySelectorAll(selector) {
      assert.strictEqual(selector, 'a[href]');
      return anchors;
    }
  };
  const { context } = loadScript(file, { document, window: { location: { href: 'https://attacker.example/forms' } } });
  const pdfs = await context.findPdfLinks();
  const match = pdfs.find(pdf => pdf.url === href);
  assert.ok(match, `${file} did not return ${href}`);
  return match.text;
}

async function main() {
  if (!FIXTURE) {
    throw new Error('usage: node csv_export.test.js /tmp/form-genome-csv-formula.json');
  }
  const fixture = JSON.parse(fs.readFileSync(FIXTURE, 'utf8'));
  const upload = fixture.upload_result;
  const emptyTitle = fixture.empty_title_result;
  const whitespace = fixture.whitespace_result;

  const generators = reportGenerators();
  assert.ok(generators.length >= 9, `expected every reportGenerator.js copy, found ${generators.length}`);

  const formulaUrl = 'https://attacker.example/forms/application.pdf';
  const safeUrl = 'https://attacker.example/forms/permit.pdf';
  const whitespaceUrl = 'https://attacker.example/forms/whitespace.pdf';
  const linkUrls = {
    equals: 'https://attacker.example/forms/equals.pdf',
    plus: 'https://attacker.example/forms/plus.pdf',
    minus: 'https://attacker.example/forms/minus.pdf',
    at: 'https://attacker.example/forms/at.pdf'
  };
  const anchorText = {
    equals: '=1+1',
    plus: '+2+2',
    minus: '-3+3',
    at: '@4+4'
  };
  // findPdfLinks trims the anchor. Leading tab or CR is removed and the
  // remaining "=1+1" is what the report receives.
  const trimmedAway = {
    tab: '\t=1+1',
    cr: '\r=1+1'
  };

  const scripts = contentScripts();
  assert.ok(scripts.length > 0, 'no content scripts found');
  const copied = {};
  for (const file of scripts) {
    const source = fs.readFileSync(file, 'utf8');
    if (!source.includes('async function findPdfLinks')) continue;
    for (const [name, href] of Object.entries(linkUrls)) {
      const text = await copiedLinkText(file, href, anchorText[name]);
      assert.strictEqual(text, anchorText[name], `${file} did not copy ${name} anchor text`);
      copied[name] = text;
    }
    for (const [name, text] of Object.entries(trimmedAway)) {
      const href = `https://attacker.example/forms/${name}.pdf`;
      const stored = await copiedLinkText(file, href, text);
      assert.strictEqual(stored, '=1+1', `${file} trim of ${name}`);
    }
    console.log(`content_script_copies_link_text ${path.relative(ROOT, file)}`);
  }

  const cache = {
    [`analysis_${hashUrl(formulaUrl)}`]: upload,
    [`analysis_${hashUrl(safeUrl)}`]: {
      success: true,
      complexity_score: 3,
      title: 'Member Application',
      entity: 'Example Agency',
      payment_amount: '100.00',
      form_purpose: 'Apply for a permit',
      action_type: 'Disclosure (No Signature)',
      confidence_tier: 'High',
      industry_vertical: 'Government',
      industry_subvertical: 'Permits',
      pages: 2,
      total_field_count: 4
    },
    [`analysis_${hashUrl(whitespaceUrl)}`]: whitespace,
    [`analysis_${hashUrl(linkUrls.equals)}`]: emptyTitle,
    [`analysis_${hashUrl(linkUrls.plus)}`]: emptyTitle,
    [`analysis_${hashUrl(linkUrls.minus)}`]: emptyTitle,
    [`analysis_${hashUrl(linkUrls.at)}`]: emptyTitle
  };
  const pdfs = [
    { url: formulaUrl, text: 'Safe Link Label', language_count: 1 },
    { url: safeUrl, text: 'Permit form', language_count: 1 },
    { url: whitespaceUrl, text: 'Whitespace form', language_count: 1 },
    { url: linkUrls.equals, text: copied.equals, language_count: 1 },
    { url: linkUrls.plus, text: copied.plus, language_count: 1 },
    { url: linkUrls.minus, text: copied.minus, language_count: 1 },
    { url: linkUrls.at, text: copied.at, language_count: 1 }
  ];

  const formulaExpected = {
    'Form Name': upload.title,
    'Entity Name': upload.entity,
    'PDF URL': formulaUrl,
    'Action Type': upload.action_type,
    'Payment Amount': upload.payment_amount,
    'Form Purpose': upload.form_purpose,
    'Industry Vertical': upload.industry_vertical,
    'Industry Subvertical': upload.industry_subvertical,
    'Estimated Signer Time': upload.estimated_signer_time,
    'Estimated Processing Time': upload.estimated_processing_time,
    'Confidence Tier': upload.confidence_tier,
    'Payment Required': 'Yes'
  };
  const safeExpected = {
    'Form Name': 'Member Application',
    'Entity Name': 'Example Agency',
    'PDF URL': safeUrl,
    'Action Type': 'Disclosure (No Signature)',
    'Payment Amount': '100.00',
    'Form Purpose': 'Apply for a permit',
    'Industry Vertical': 'Government',
    'Industry Subvertical': 'Permits',
    'Confidence Tier': 'High'
  };

  for (const file of generators) {
    const csv = exportCsv(file, cache, pdfs);
    const records = rowObject(csv);
    const byUrl = Object.fromEntries(records.map(record => [record['PDF URL'], record]));
    assertRow(byUrl[formulaUrl], formulaExpected, path.relative(ROOT, file));
    assertRow(byUrl[safeUrl], safeExpected, `${path.relative(ROOT, file)} safe row`);
    assert.strictEqual(
      byUrl[formulaUrl]['Form Name'],
      expectedCell(upload.title),
      `${file} used the link label instead of the analysis title`
    );
    assertRow(byUrl[whitespaceUrl], {
      'Form Name': whitespace.title,
      'Entity Name': whitespace.entity,
      'PDF URL': whitespaceUrl
    }, `${path.relative(ROOT, file)} whitespace prefixes`);
    for (const [name, href] of Object.entries(linkUrls)) {
      assert.strictEqual(
        byUrl[href]['Form Name'],
        expectedCell(copied[name]),
        `${path.relative(ROOT, file)} link text ${name}`
      );
    }
    console.log(`csv_export_neutralizes_formula_fields ${path.relative(ROOT, file)}`);
  }
}

main().catch(error => {
  console.error(error);
  process.exit(1);
});
