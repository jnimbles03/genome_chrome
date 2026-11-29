// Form Genome Chrome Extension - Content Script
// Detects PDFs on the current page and finds all PDF links

// Check if current page is a PDF
const isPdfPage = () => {
  const url = window.location.href;
  return url.endsWith('.pdf') ||
    url.includes('.pdf?') ||
    url.includes('type=application/pdf') ||
    document.contentType === 'application/pdf';
};

// Page content decides how many links match, so network validation only runs
// for a popup-requested scan and is capped per scan.
const MAX_VALIDATIONS_PER_SCAN = 5;
const MAX_CACHED_VALIDATIONS = 200;
const RESCAN_INTERVAL_MS = 1000;

const validationCache = new Map();

// Validate URL accessibility and type
function validatePdfUrl(url) {
  if (validationCache.has(url)) {
    return validationCache.get(url);
  }

  const validationPromise = (async () => {
    try {
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 3000);

      const response = await fetch(url, {
        method: 'HEAD',
        signal: controller.signal,
        mode: 'no-cors' // Avoid CORS issues for HEAD requests
      });

      clearTimeout(timeoutId);

      return {
        accessible: response.ok || response.type === 'opaque', // opaque = no-cors success
        contentType: response.headers.get('Content-Type'),
        status: response.status
      };
    } catch (error) {
      // Timeout or network error
      return { accessible: false, status: 0, error: error.message };
    }
  })();

  if (validationCache.size >= MAX_CACHED_VALIDATIONS) {
    validationCache.delete(validationCache.keys().next().value);
  }
  validationCache.set(url, validationPromise);
  return validationPromise;
}

function applyValidation(pdf, validation) {
  if (!validation.accessible) {
    // URL is broken/truncated (404) or blocked (403)
    pdf.action = 'navigate'; // User must click link first
    pdf.badge_type = 'warning';
  } else if (validation.contentType && validation.contentType.includes('pdf')) {
    // Direct PDF that's accessible
    pdf.action = 'analyze';
    pdf.is_implicit = false; // Actually a direct PDF
    pdf.badge_type = 'success';
  } else {
    // Landing page with valid URL
    pdf.action = 'peek';
    pdf.badge_type = 'info';
  }
}

// Validate implicit forms, sending at most MAX_VALIDATIONS_PER_SCAN new requests.
// Links beyond the budget stay as 'peek' and are resolved when the user opens them.
async function validateImplicitForms(pdfs) {
  let budget = MAX_VALIDATIONS_PER_SCAN;
  const pending = [];
  for (const pdf of pdfs) {
    if (!pdf.is_implicit) continue;
    if (!validationCache.has(pdf.url)) {
      if (budget <= 0) continue;
      budget--;
    }
    pending.push(validatePdfUrl(pdf.url).then(validation => applyValidation(pdf, validation)));
  }
  await Promise.all(pending);
  return pdfs;
}

let validatedScanInFlight = null;

function scanAndValidatePdfLinks() {
  if (!validatedScanInFlight) {
    validatedScanInFlight = validateImplicitForms(findPdfLinks()).finally(() => {
      validatedScanInFlight = null;
    });
  }
  return validatedScanInFlight;
}

// Find all PDF links on the page and group by language (no network requests)
function findPdfLinks() {
  const links = document.querySelectorAll('a[href]');
  const pdfMap = new Map(); // Key: Base form name, Value: Object with details

  // Keywords that suggest a link is a form even if no .pdf extension
  const formKeywords = ['/form/', '/forms/', '/resource/', '/document/', 'form-', '-form', 'application', 'authorization', 'instructions'];
  const excludeKeywords = ['.html', '.php', '.aspx', '.jsp', '#', 'javascript:'];

  links.forEach(link => {
    const href = link.href.toLowerCase();
    const text = link.textContent.trim();

    const isDirectPdf = href.endsWith('.pdf') || href.includes('.pdf?');
    const hasFormKeyword = formKeywords.some(kw => href.includes(kw) || text.toLowerCase().includes(kw));
    const isExcluded = excludeKeywords.some(kw => href.includes(kw)) && !isDirectPdf;

    if (href && (isDirectPdf || (hasFormKeyword && !isExcluded))) {
      // Extract filename or slug
      const urlParts = link.href.split('/');
      const rawFilename = urlParts[urlParts.length - 1].split('?')[0] || "Implicit Form";

      // Detect language
      // Patterns: _es, -es, _sp, -sp, _vie, -vie, (Spanish), (Español)
      const langRegex = /[-_](es|sp|vie|chi|rus|zho|kor|tag|hmn)[-_\.]|\((Spanish|Español|Vietnamese|Chinese|Russian|Korean|Tagalog)\)/i;
      let isNonEnglish = langRegex.test(rawFilename) || langRegex.test(text);

      // --- NEW: Proximity Language Detection (for Schwab-style siblings) ---
      // Check the next few siblings for language indicators
      if (!isNonEnglish) {
        let sibling = link.nextSibling;
        let searchDepth = 3;
        while (sibling && searchDepth > 0) {
          const sibText = sibling.textContent || "";
          if (langRegex.test(sibText)) {
            // We found a language sibling, this suggests the current link is part of a group
            // We don't mark THIS link as non-English, but we note it for grouping later
          }
          sibling = sibling.nextSibling;
          searchDepth--;
        }
      }

      // Determine base name (remove language suffix for grouping)
      let baseName = rawFilename.replace(langRegex, '').replace(/[-_]\.pdf$/i, '.pdf');

      // Generate a grouping key
      const groupKey = baseName.replace(/\.pdf$/i, '').toLowerCase().trim() || text.toLowerCase().trim();

      if (!pdfMap.has(groupKey)) {
        pdfMap.set(groupKey, {
          url: link.href,
          filename: rawFilename,
          text: text || rawFilename,
          language_count: 1,
          is_english: !isNonEnglish,
          is_implicit: !isDirectPdf,
          variations: [rawFilename],
          action: 'unknown' // Will be determined by validation
        });
      } else {
        const entry = pdfMap.get(groupKey);
        entry.language_count += 1;
        if (!entry.variations.includes(rawFilename)) {
          entry.variations.push(rawFilename);
        }

        // If the existing entry was non-English and this one IS English, swap them
        if (!entry.is_english && !isNonEnglish) {
          entry.url = link.href;
          entry.filename = rawFilename;
          entry.text = text || rawFilename;
          entry.is_english = true;
          entry.is_implicit = !isDirectPdf;
        }
      }
    }
  });

  const pdfs = Array.from(pdfMap.values());
  pdfs.forEach(pdf => {
    if (pdf.is_implicit) {
      // Unvalidated implicit form: treat as a landing page until checked
      pdf.action = 'peek';
      pdf.badge_type = 'info';
    } else {
      // Direct PDF link
      pdf.action = 'analyze';
      pdf.badge_type = 'success';
    }
  });

  return pdfs;
}

// Helper function to safely send messages (handles extension reload)
function safeSendMessage(message) {
  try {
    chrome.runtime.sendMessage(message, (response) => {
      // Check for errors (like extension context invalidated)
      if (chrome.runtime.lastError) {
        // Extension was reloaded - silently ignore
        console.debug('Extension reloaded, ignoring message:', chrome.runtime.lastError.message);
      }
    });
  } catch (error) {
    // Extension context invalidated - silently ignore
    console.debug('Extension context invalidated:', error.message);
  }
}

// Wait for DOM to be fully ready before initial scan
async function performInitialScan() {
  if (isPdfPage()) {
    safeSendMessage({
      type: 'PDF_DETECTED',
      url: window.location.href,
      isPdfPage: true
    });
  } else {
    // Send list of PDF links found on page
    const pdfLinks = findPdfLinks();
    if (pdfLinks.length > 0) {
      safeSendMessage({
        type: 'PDF_LINKS_FOUND',
        pdfs: pdfLinks,
        pageUrl: window.location.href
      });
    }
  }
}

// Perform initial scan when DOM is ready
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', performInitialScan);
} else {
  // DOM already loaded
  performInitialScan();
}

// Listen for messages from popup
chrome.runtime.onMessage.addListener((request, sender, sendResponse) => {
  if (request.type === 'SCAN_FOR_PDFS') {
    if (isPdfPage()) {
      sendResponse({
        isPdfPage: true,
        url: window.location.href
      });
    } else {
      scanAndValidatePdfLinks().then(pdfLinks => {
        sendResponse({
          isPdfPage: false,
          pdfs: pdfLinks,
          pageUrl: window.location.href
        });
      });
      return true; // Keep channel open for async response
    }
  }
});

// Watch for dynamically added PDF links (for infinite scroll, pagination, etc.)
let lastPdfCount = 0;
let rescanTimer = null;

// Throttled: mutations while a rescan is scheduled are folded into it.
const observer = new MutationObserver(() => {
  if (rescanTimer) return;
  rescanTimer = setTimeout(() => {
    rescanTimer = null;
    const currentPdfs = findPdfLinks();
    if (currentPdfs.length !== lastPdfCount) {
      lastPdfCount = currentPdfs.length;
      safeSendMessage({
        type: 'PDF_LINKS_UPDATED',
        pdfs: currentPdfs,
        pageUrl: window.location.href
      });
    }
  }, RESCAN_INTERVAL_MS);
});

// Start observing for DOM changes
observer.observe(document.body, {
  childList: true,
  subtree: true
});
