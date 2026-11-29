// Load a team dashboard page and run its real Export CSV click.
// The forms list is the JSON body returned by GET /api/team/forms.
const fs = require('fs');
const { JSDOM } = require('jsdom');

const htmlPath = process.argv[2];
const jsPath = process.argv[3];
const payloadPath = process.argv[4];
const outPath = process.argv[5];

const payload = JSON.parse(fs.readFileSync(payloadPath, 'utf8'));
const expectedCount = Array.isArray(payload.forms) ? payload.forms.length : 0;
const html = fs.readFileSync(htmlPath, 'utf8');

const dom = new JSDOM(html, {
  url: 'http://extension.local/dashboard/team-dashboard.html',
  runScripts: 'outside-only'
});
const { window } = dom;

const store = {};
const storageLocal = {
  async get(key) {
    if (typeof key === 'string') {
      return { [key]: store[key] };
    }
    return { ...store };
  },
  async set(items) {
    Object.assign(store, items);
  }
};
window.browser = { storage: { local: storageLocal, sync: storageLocal } };
window.chrome = window.browser;
window.API_BASE_URL = 'http://api.local';
window.alert = () => {};

const blobs = [];
window.URL.createObjectURL = (blob) => {
  blobs.push(blob);
  return 'blob:captured';
};
window.URL.revokeObjectURL = () => {};

window.fetch = async (url) => {
  const href = String(url);
  if (!href.endsWith('/api/team/forms?limit=1000')) {
    return { ok: false, status: 404, json: async () => ({ ok: false }) };
  }
  return { ok: true, status: 200, json: async () => payload };
};

const pageErrors = [];
window.addEventListener('error', (event) => {
  pageErrors.push(String(event.error || event.message));
});

window.eval(fs.readFileSync(jsPath, 'utf8'));

function formCount() {
  const el = window.document.getElementById('formCount');
  return el ? el.textContent : '';
}

async function waitForForms() {
  const deadline = Date.now() + 5000;
  while (Date.now() < deadline) {
    if (formCount() === `${expectedCount} forms`) {
      return;
    }
    if (pageErrors.length) {
      break;
    }
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  if (formCount() !== `${expectedCount} forms`) {
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
  }
  const secondDeadline = Date.now() + 5000;
  while (Date.now() < secondDeadline) {
    if (formCount() === `${expectedCount} forms`) {
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  throw new Error(
    `dashboard did not list ${expectedCount} forms (count=${JSON.stringify(formCount())}, errors=${pageErrors.join(' | ')})`
  );
}

(async () => {
  await waitForForms();
  const button = window.document.getElementById('exportAllCSV');
  if (!button) {
    throw new Error('exportAllCSV button is missing');
  }
  try {
    button.click();
  } catch (error) {
    console.error(String(error));
  }
  if (!blobs.length) {
    throw new Error('Export CSV did not build a file');
  }
  const reader = new window.FileReader();
  const text = await new Promise((resolve, reject) => {
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(reader.error);
    reader.readAsText(blobs[0]);
  });
  fs.writeFileSync(outPath, text);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
