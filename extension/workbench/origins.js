const WBDeskOrigins = (() => {
  const ALLOWED = new Set([
    'http://127.0.0.1:18765',
    'http://localhost:18765',
    'http://203.0.113.10',
    'https://203.0.113.10',
    'http://wb.example.com',
    'https://wb.example.com',
    'http://www.wb.example.com',
    'https://www.wb.example.com',
  ]);
  function normalize(raw) {
    try {
      return new URL(String(raw || '')).origin;
    } catch {
      return '';
    }
  }
  function isAllowed(raw) {
    return ALLOWED.has(normalize(raw));
  }
  return { ALLOWED, normalize, isAllowed };
})();
