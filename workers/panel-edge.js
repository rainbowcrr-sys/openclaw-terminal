// panel-edge —— 管理终端入口 openclawterminal.rainbowcrrsys.de5.net
//
// 两条职责：
//  1) /io/*  ：同域反代到 VM 的 PTY HTTP 服务（/io/out 长轮询、/io/in 直写 fd）
//              不经过 GitHub API，端到端约 0.1~0.3 秒，接近本地终端
//  2) 其它路径：校验口令后，直接从仓库返回终端页 index.html
//
// 口令由部署时 secrets 注入；未带 ?k= 或 Cookie 一律 401。
const PANEL_KEY = '__PANEL_KEY__';
const RAW_PAGE = 'https://raw.githubusercontent.com/rainbowcrr-sys/openclaw-terminal/main/index.html?v=';
const API_STATE = 'https://api.github.com/repos/rainbowcrr-sys/openclaw-terminal-status/contents/services.json?ref=main&t=';
const RAW_STATE = 'https://raw.githubusercontent.com/rainbowcrr-sys/openclaw-terminal-status/main/services.json?v=';
const COOKIE = 'panel_key=' + PANEL_KEY +
  '; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=2592000';

let CACHE = { at: 0, data: null };

function denied() {
  return new Response('{"ok":false}', {
    status: 401,
    headers: { 'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store' }
  });
}

function unavailable(msg) {
  return new Response(
    '{"ok":false,"err":' + JSON.stringify(String(msg || 'io 隧道未就绪')) + '}',
    { status: 502, headers: { 'Content-Type': 'application/json; charset=utf-8',
                              'Cache-Control': 'no-store' } }
  );
}

async function state() {
  if (CACHE.data && Date.now() - CACHE.at < 5000) return CACHE.data;
  const urls = [API_STATE + Date.now(), RAW_STATE + Date.now(),
                'https://raw.githubusercontent.com/rainbowcrr-sys/openclaw-terminal/main/state/services.json?v=' + Date.now()];
  const rs = await Promise.allSettled(urls.map(async (u) => {
    const r = await fetch(u, {
      cf: { cacheTtl: 0, cacheEverything: false },
      headers: { 'Accept': 'application/vnd.github.raw',
                 'User-Agent': 'openclaw-terminal-terminal-edge',
                 'Cache-Control': 'no-cache' }
    });
    if (!r.ok) throw new Error('http ' + r.status);
    const d = await r.json();
    if (!d || typeof d.status !== 'string') throw new Error('bad shape');
    return d;
  }));
  const ok = rs.filter(x => x.status === 'fulfilled').map(x => x.value);
  if (ok.length) {
    ok.sort((a, b) => (Number(b.version) || 0) - (Number(a.version) || 0));
    CACHE = { at: Date.now(), data: ok[0] };
    return ok[0];
  }
  return CACHE.data;
}

async function proxyIo(request, u) {
  const s = await state();
  if (!s || s.status !== 'ready' || !s.io) return unavailable('io 隧道未就绪');
  try {
    const t = new URL(s.io);
    const dest = new URL(request.url);
    dest.protocol = t.protocol;
    dest.host = t.host;
    const h = new Headers(request.headers);
    h.set('Host', t.host);
    h.set('X-Forwarded-Host', u.host);
    h.set('X-Forwarded-Proto', 'https');
    const init = { method: request.method, headers: h, redirect: 'manual' };
    if (request.method !== 'GET' && request.method !== 'HEAD') init.body = request.body;
    return await fetch(new Request(dest, init));
  } catch (e) {
    return unavailable(String(e.message || e).slice(0, 90));
  }
}

async function page() {
  try {
    const r = await fetch(RAW_PAGE + Date.now(), {
      cf: { cacheTtl: 0, cacheEverything: false },
      headers: { 'Accept': 'text/plain', 'User-Agent': 'openclaw-terminal-terminal-edge',
                 'Cache-Control': 'no-cache' }
    });
    if (!r.ok) throw new Error('http ' + r.status);
    const html = await r.text();
    if (html.length < 500) throw new Error('short body');
    return new Response(html, { status: 200, headers: {
      'Content-Type': 'text/html; charset=utf-8',
      'Cache-Control': 'no-store, no-cache, must-revalidate',
      'X-Content-Type-Options': 'nosniff',
      'Referrer-Policy': 'no-referrer'
    } });
  } catch (e) {
    return new Response(
      '<meta charset="utf-8"><body style="font:15px/1.7 system-ui;padding:40px;text-align:center">'
      + '终端页暂时取不到，请刷新重试</body>',
      { status: 502, headers: { 'Content-Type': 'text/html; charset=utf-8',
                                 'Cache-Control': 'no-store' } });
  }
}

async function handle(request) {
  const u = new URL(request.url);
  const byUrl = u.searchParams.get('k') === PANEL_KEY;
  const byCookie = (request.headers.get('Cookie') || '').includes('panel_key=' + PANEL_KEY);
  if (!byUrl && !byCookie) return denied();

  // 低延迟主通道：同域 /io/* 反代到 VM 的 PTY，页面不跨域、不绕 GitHub API
  if (u.pathname.startsWith('/io/')) return proxyIo(request, u);

  const resp = await page();
  if (byUrl && resp.status === 200) {
    const h = new Headers(resp.headers);
    h.append('Set-Cookie', COOKIE);
    return new Response(resp.body, { status: 200, headers: h });
  }
  return resp;
}

addEventListener('fetch', e => e.respondWith(handle(e.request)));
