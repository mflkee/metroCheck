const AGENT_URL = 'http://127.0.0.1:8003';
const FGIS_URLS = [
  'https://fgis.gost.ru/*',
  'https://*.fgis.gost.ru/*',
];

let knownTokens = new Set();
let pendingTokens = [];

function log(...args) {
  console.log('[ARSHIN]', ...args);
}

function looksLikeJwt(value) {
  return typeof value === 'string'
    && value.startsWith('eyJ')
    && value.split('.').length >= 2;
}

async function sendTokenToAgent(token, key = 'manual', source = 'popup', force = false) {
  if (!looksLikeJwt(token)) {
    log('Пропуск: значение не похоже на JWT');
    return { ok: false, error: 'not a jwt' };
  }

  if (!force && knownTokens.has(token)) {
    log('Токен уже отправлялся, пропускаем');
    return { ok: true, cached: true };
  }

  try {
    const response = await fetch(AGENT_URL + '/token/callback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token, key, source }),
    });

    if (response.ok) {
      knownTokens.add(token);
      log('Токен отправлен агенту:', key, source);
      return { ok: true };
    }

    const text = await response.text();
    log('Агент ответил с ошибкой:', response.status, text);
    return { ok: false, error: 'HTTP ' + response.status + ': ' + text };
  } catch (err) {
    log('Агент недоступен, токен поставлен в очередь:', err.message);
    queueToken(token, key, source);
    return { ok: false, error: err.message, queued: true };
  }
}

function queueToken(token, key, source) {
  if (pendingTokens.some(t => t.token === token)) return;
  pendingTokens.push({ token, key, source, ts: Date.now() });
  startRetryTimer();
}

let retryTimer = null;

function startRetryTimer() {
  if (retryTimer) return;

  retryTimer = setInterval(async () => {
    if (pendingTokens.length === 0) {
      clearInterval(retryTimer);
      retryTimer = null;
      return;
    }

    log('Повторная попытка отправить', pendingTokens.length, 'токен(ов)');
    const copy = pendingTokens.slice();
    pendingTokens = [];

    for (const item of copy) {
      const result = await sendTokenToAgent(item.token, item.key, item.source, true);
      if (!result.ok && !result.cached) {
        queueToken(item.token, item.key, item.source);
      }
    }
  }, 5000);
}

function extractBearerToken(value) {
  if (!value) return null;
  let token = String(value).trim();
  if (/^bearer\s+/i.test(token)) {
    token = token.replace(/^bearer\s+/i, '').trim();
  }
  return looksLikeJwt(token) ? token : null;
}

function extractJwtFromCookie(value) {
  if (!value) return null;
  const match = String(value).match(
    /eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{0,}/
  );
  return match ? match[0] : null;
}

function handleRequestHeaders(details) {
  const headers = details.requestHeaders || [];

  const auth = headers.find(
    header => header.name && header.name.toLowerCase() === 'authorization'
  );
  if (auth) {
    const token = extractBearerToken(auth.value);
    if (token) {
      log('Перехвачен Authorization:', details.method, details.url);
      sendTokenToAgent(token, 'authorization', 'webRequest');
      return;
    }
  }

  // Резервный вариант: JWT может прийти в Cookie.
  const cookie = headers.find(
    header => header.name && header.name.toLowerCase() === 'cookie'
  );
  if (cookie) {
    const token = extractJwtFromCookie(cookie.value);
    if (token) {
      log('Перехвачен JWT из Cookie:', details.method, details.url);
      sendTokenToAgent(token, 'cookie', 'webRequest');
    }
  }
}

// MV3: webRequest доступен только для наблюдения, без блокировки.
if (chrome.webRequest && chrome.webRequest.onBeforeSendHeaders) {
  try {
    chrome.webRequest.onBeforeSendHeaders.addListener(
      handleRequestHeaders,
      { urls: FGIS_URLS },
      ['requestHeaders', 'extraHeaders']
    );
  } catch (err) {
    log('extraHeaders не поддерживается, повторяю без него:', err.message);
    chrome.webRequest.onBeforeSendHeaders.addListener(
      handleRequestHeaders,
      { urls: FGIS_URLS },
      ['requestHeaders']
    );
  }
} else {
  log('webRequest недоступен: проверьте разрешение webRequest в manifest.json');
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  switch (msg.type) {
    case 'token_found':
      sendTokenToAgent(msg.token, msg.key, msg.source)
        .then(result => sendResponse(result))
        .catch(err => sendResponse({ ok: false, error: err.message }));
      return true;

    case 'storage_dump':
      log('Storage dump:', msg.dump);
      fetch(AGENT_URL + '/token/discover', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(msg.dump),
      }).catch(() => {});
      sendResponse({ ok: true });
      break;

    case 'send_token':
      // Ручная отправка всегда принудительная: токен мог быть уже отправлен,
      // а файл на сервере — уже прочитан и переименован в .used.
      sendTokenToAgent(msg.token, msg.key, msg.source, true)
        .then(result => sendResponse(result))
        .catch(err => sendResponse({ ok: false, error: err.message }));
      return true;

    case 'check_agent':
      fetch(AGENT_URL + '/health')
        .then(r => r.json().then(data => sendResponse({ ok: true, data })))
        .catch(err => sendResponse({ ok: false, error: err.message }));
      return true;
  }
});
