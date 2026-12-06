// site-edge —— 主站固定入口 framework.rainbowcrrsys.de5.net
// service-worker 格式，可用 application/javascript 直接 PUT 到 Cloudflare。
const API_STATE = 'https://api.github.com/repos/rainbowcrr-sys/openclaw-terminal-status/contents/services.json?ref=main&t=';
const RAW_STATE = 'https://raw.githubusercontent.com/rainbowcrr-sys/openclaw-terminal-status/main/services.json?v=';
// 双源 + 短缓存：任一源被缓存/限流都能拿到最新状态；读失败沿用上次值，不乱切到切换页
let CACHE = { at: 0, data: null };
const SWITCH = JSON.stringify({ status: 'switching', retry: 10, msg: '服务切换中，请刷新' });

function switching() {
  return new Response(SWITCH, {
    status: 503,
    headers: {
      'Content-Type': 'text/plain; charset=utf-8',
      'Refresh': '10',
      'Retry-After': '10',
      'Cache-Control': 'no-store'
    }
  });
}

// 源站隧道不可达 / 回源 5xx：诚实告知正在恢复。
// 早期空站点时这里返回过 {"ok":true} 并伪装 200，网站建好后就成了
// 「站挂了却显示正常」的假象，已废弃。
function recovering() {
  return new Response('服务正在恢复，请稍后刷新\n', {
    status: 503,
    headers: {
      'Content-Type': 'text/plain; charset=utf-8',
      'Refresh': '10',
      'Retry-After': '10',
      'Cache-Control': 'no-store'
    }
  });
}

async function state() {
  const soft = CACHE.data && Date.now() - CACHE.at < 8000;
  if (soft) return CACHE.data;
  const urls = [API_STATE + Date.now(), RAW_STATE + Date.now(),
                'https://raw.githubusercontent.com/rainbowcrr-sys/openclaw-terminal/main/state/services.json?v=' + Date.now()];
  // 三源并发，取 version 最新的一份：镜像即使落后几分钟也不会把用户卡在旧切换页
  const rs = await Promise.allSettled(urls.map(async (u) => {
    const r = await fetch(u, {
      cf: { cacheTtl: 0, cacheEverything: false },
      headers: { 'Accept': 'application/vnd.github.raw',
                 'User-Agent': 'openclaw-terminal-edge',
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

async function handle(request) {
  const s = await state();
  // 影子机没绿 / 状态不是 ready —— 一律等，绝不把半启动的机器露出去
  if (!s || s.status !== 'ready' || !s.site) return switching();

  try {
    const t = new URL(s.site);
    const u = new URL(request.url);
    u.protocol = t.protocol;
    u.host = t.host;
    const h = new Headers(request.headers);
    h.set('Host', t.host);                       // 隧道按域名回源
    h.set('X-Forwarded-Host', new URL(request.url).host);
    h.set('X-Forwarded-Proto', 'https');
    const init = { method: request.method, headers: h, redirect: 'manual' };
    if (request.method !== 'GET' && request.method !== 'HEAD') init.body = request.body;
    const resp = await fetch(new Request(u, init));
    // 回源 5xx 说明源站没起来，别把错误页当正常内容透出去
    if (resp.status >= 500) return recovering();
    return resp;
  } catch (e) { return recovering(); }
}

addEventListener('fetch', e => e.respondWith(handle(e.request)));
