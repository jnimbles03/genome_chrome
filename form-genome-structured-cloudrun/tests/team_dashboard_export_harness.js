'use strict';

// Loads a team-dashboard.js script and runs its real loadAllTeamForms and
// exportAllToCSV functions. The forms payload is the JSON body of
// GET /api/team/forms, read from stdin. The CSV text is written to stdout.
//
// Browser objects that the script touches while building the file are stubbed.
// Those stubs do not rewrite cell values. Fetch returns the stdin payload and
// does not open a network connection.

const fs = require('fs');
const vm = require('vm');

const scriptPath = process.argv[2];
if (!scriptPath) {
  process.stderr.write('usage: team_dashboard_export_harness.js <team-dashboard.js>\n');
  process.exit(2);
}

const payload = fs.readFileSync(0, 'utf8');
JSON.parse(payload);

function makeElement(id) {
  const element = {
    id: id || '',
    style: {},
    dataset: {},
    value: id === 'filterSelect' ? 'all' : '',
    href: '',
    download: '',
    classList: {
      toggle() {},
      add() {},
      remove() {},
      contains() {
        return false;
      },
    },
    addEventListener() {},
    appendChild(child) {
      return child;
    },
    setAttribute() {},
    getAttribute() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    querySelector() {
      return null;
    },
    click() {},
  };
  let text = '';
  Object.defineProperty(element, 'textContent', {
    get() {
      return text;
    },
    set(value) {
      text = value == null ? '' : String(value);
    },
  });
  Object.defineProperty(element, 'innerHTML', {
    get() {
      return text
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
    },
    set(value) {
      text = value == null ? '' : String(value);
    },
  });
  return element;
}

function makeDocument() {
  const elements = new Map();
  return {
    addEventListener() {},
    createElement(tag) {
      return makeElement(tag);
    },
    getElementById(id) {
      if (!elements.has(id)) {
        elements.set(id, makeElement(id));
      }
      return elements.get(id);
    },
    querySelectorAll() {
      return [];
    },
    querySelector() {
      return null;
    },
  };
}

let captured = null;

function Blob(parts) {
  if (!(this instanceof Blob)) {
    return new Blob(parts);
  }
  this.text = (parts || []).map((part) => String(part)).join('');
  captured = this.text;
}

const sandbox = {
  console: {
    log(...args) {
      process.stderr.write(args.map(String).join(' ') + '\n');
    },
    error(...args) {
      process.stderr.write(args.map(String).join(' ') + '\n');
    },
    warn(...args) {
      process.stderr.write(args.map(String).join(' ') + '\n');
    },
    info(...args) {
      process.stderr.write(args.map(String).join(' ') + '\n');
    },
  },
  Date,
  Math,
  JSON,
  parseFloat,
  parseInt,
  isNaN,
  Number,
  String,
  Boolean,
  Object,
  Array,
  Promise,
  RegExp,
  Error,
  TypeError,
  encodeURIComponent,
  decodeURIComponent,
  setTimeout,
  clearTimeout,
  Blob,
  URL: {
    createObjectURL() {
      return 'blob:captured';
    },
    revokeObjectURL() {},
  },
  alert(message) {
    throw new Error('alert: ' + message);
  },
  document: makeDocument(),
  API_BASE_URL: 'http://team-dashboard.invalid',
  fetch: async function fetch(url) {
    const href = String(url);
    if (!href.includes('/api/team/forms')) {
      throw new Error('unexpected fetch ' + href);
    }
    return {
      ok: true,
      async json() {
        return JSON.parse(payload);
      },
    };
  },
};

sandbox.window = sandbox;
sandbox.globalThis = sandbox;
sandbox.self = sandbox;

vm.createContext(sandbox);
const code = fs.readFileSync(scriptPath, 'utf8');
vm.runInContext(code, sandbox, { filename: scriptPath });

async function main() {
  if (typeof sandbox.loadAllTeamForms !== 'function') {
    throw new Error('loadAllTeamForms is not defined on ' + scriptPath);
  }
  if (typeof sandbox.exportAllToCSV !== 'function') {
    throw new Error('exportAllToCSV is not defined on ' + scriptPath);
  }
  await sandbox.loadAllTeamForms();
  sandbox.exportAllToCSV();
  if (captured == null) {
    throw new Error('exportAllToCSV did not build a CSV');
  }
  process.stdout.write(captured);
}

main().catch((error) => {
  process.stderr.write((error && error.stack) || String(error));
  process.stderr.write('\n');
  process.exit(1);
});
