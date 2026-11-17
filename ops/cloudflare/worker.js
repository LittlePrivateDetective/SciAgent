/**
 * SciAgent 演示实例 —— Cloudflare Worker 反向代理 + 静态缓存 + 定时保活
 *
 * 部署方式（Cloudflare 控制台，和 EchoMirror 面试助手同一套流程）：
 *   Workers & Pages → 选中 sciagent-proxy → 编辑代码 → 全选粘贴本文件 → Deploy
 *   → Settings → Variables：加 SHARECODE = CHBCOXLVVO（明文即可）
 *   → Settings → Trigger events → Cron Triggers：加 `*/5 * * * *`（每 5 分钟，5 位）
 *   → Settings → Domains & Routes → Add Custom Domain：sciagent.zp-avatar.cn
 *
 * 为什么照抄 EchoMirror 的三件套：
 *   1) 静态资源走 Cloudflare 边缘缓存：app.js / style.css / 页图第二次访问不回源；
 *      前端静态资源都带 ?v=65，改版自动换 key，不会拿到旧缓存。
 *   2) Cron 每 5 分钟打一次 POST /api/warm：只续图谱/未来工作缓存，不烧 token，
 *      容器不休眠，评委点开就是热态。
 *   3) 自定义域名必须走 Worker 而不是纯 CNAME：纯 DNS 没有地方挂定时器。
 *
 * 和 EchoMirror 不同的地方：
 *   - API 与 SSE 一律 no-store，绝不能被边缘缓存，否则"逐字输出"会整段蹦出来；
 *   - 增加 20s 超时 + 重试一次 + 自愈唤醒页：上游冷启动偶发 >100s，
 *     不能把 Cloudflare 的全英文 504 直接丢给评委。
 *
 * 怎么确认新版已生效：
 *   curl -I https://sciagent.zp-avatar.cn/ | grep -i x-sciagent-worker
 *   应看到 x-sciagent-worker: sci-worker-20261117.1
 */

const UPSTREAM = "https://sciagent-research.app.workbuddy.host";
const WORKER_TAG = "sci-worker-20261117.1";

/** 单次尝试上限。两次加起来仍远低于 Cloudflare 的 100 秒边缘超时 */
const TIMEOUT_GET_MS = 20000;
/** 非 GET（问答/SSE/上传）：首字节确实慢，给宽一点，但只试一次 */
const TIMEOUT_WRITE_MS = 85000;

/** 只有静态资源可缓存；HTML / API / SSE 一律不缓存 */
const CACHEABLE = /\.(png|jpe?g|webp|gif|svg|ico|css|js|mjs|woff2?|ttf|mp3|m4a)$/i;

/** 访客不用记分享码：回源时自动补上 */
function withSharecode(url, sharecode) {
  if (!sharecode) return url;
  if (url.searchParams.has("sharecode")) return url;
  url.searchParams.set("sharecode", sharecode);
  return url;
}

/** 带超时的 fetch。响应头到达就清计时器，否则长连接 SSE 会被中途掐断 */
async function fetchWithTimeout(url, init, ms) {
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), ms);
  try {
    return await fetch(url, { ...init, signal: ac.signal });
  } finally {
    clearTimeout(timer);
  }
}

/** 上游睡着时的兜底页：会说人话，并且自己重试 */
function wakingPage() {
  const html = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<meta http-equiv="refresh" content="6" />
<title>SciAgent · 正在唤醒实例</title>
<style>
  :root { color-scheme: light dark; }
  body { margin:0; min-height:100dvh; display:grid; place-items:center;
         font:16px/1.7 system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
         background:#0f1115; color:#e6e8ee; }
  .box { max-width:520px; padding:40px 32px; text-align:center; }
  h1 { font-size:22px; margin:0 0 12px; font-weight:600; }
  p { margin:8px 0; color:#9aa3b2; }
  .bar { height:3px; width:180px; margin:26px auto 0; border-radius:2px;
         background:#20242e; overflow:hidden; }
  .bar i { display:block; height:100%; width:40%; border-radius:2px;
           background:#4f7cff; animation:run 1.4s ease-in-out infinite; }
  @keyframes run { 0%{transform:translateX(-100%)} 100%{transform:translateX(250%)} }
  a { color:#7b98ff; }
</style>
</head>
<body>
  <div class="box">
    <h1>正在唤醒演示实例</h1>
    <p>这个实例为省资源会休眠，唤醒需要十几秒到一分钟。</p>
    <p>页面会在 6 秒后自动重试，不用手动刷新。</p>
    <div class="bar"><i></i></div>
    <p style="margin-top:26px;font-size:13px">
      等了很久还没进来？<a href="/">点这里立即重试</a>
    </p>
  </div>
</body>
</html>`;
  return new Response(html, {
    status: 503,
    headers: {
      "content-type": "text/html; charset=utf-8",
      "cache-control": "no-store",
      "retry-after": "6",
      "x-sciagent-worker": WORKER_TAG,
    },
  });
}

function mark(response, extra = {}) {
  const out = new Headers(response.headers);
  out.set("x-sciagent-worker", WORKER_TAG);
  for (const [k, v] of Object.entries(extra)) out.set(k, v);
  return new Response(response.body, { status: response.status, headers: out });
}

export default {
  async fetch(request, env, ctx) {
    const src = new URL(request.url);
    const dst = new URL(src.pathname + src.search, UPSTREAM);
    withSharecode(dst, env.SHARECODE);

    const headers = new Headers(request.headers);
    // Host 必须交给 fetch 按目标域名填；cf-* 是 Cloudflare 内部头
    headers.delete("host");
    for (const k of [...headers.keys()]) {
      if (k.toLowerCase().startsWith("cf-")) headers.delete(k);
    }
    // 不要手动设 accept-encoding：否则 Workers 把压缩交给自己处理，
    // 下面删掉 content-encoding 后浏览器会把 gzip 字节当明文解析。

    const isRead = ["GET", "HEAD"].includes(request.method);
    const isStatic = isRead && CACHEABLE.test(src.pathname);
    const init = {
      method: request.method,
      headers,
      body: isRead ? undefined : request.body,
      redirect: "follow",
    };

    // 静态资源：命中边缘缓存直接返回，不打扰源站
    if (isStatic) {
      const cache = caches.default;
      const cacheKey = new Request(dst.toString(), { method: "GET" });
      const hit = await cache.match(cacheKey);
      if (hit) return mark(hit, { "x-edge": "hit" });
    }

    let resp = null;
    let lastErr = null;
    // 读请求可安全重发；写请求 body 是流，重发会拿到空 body，只试一次
    const attempts = isRead ? 2 : 1;
    for (let i = 0; i < attempts; i++) {
      try {
        resp = await fetchWithTimeout(
          dst.toString(), init,
          isRead ? TIMEOUT_GET_MS : TIMEOUT_WRITE_MS,
        );
        break;
      } catch (err) {
        lastErr = err;
        console.log(`[proxy] 第 ${i + 1}/${attempts} 次失败：${err.message}`);
        if (i + 1 < attempts) {
          await new Promise((r) => setTimeout(r, 1000));
        }
      }
    }

    if (!resp) {
      // 顺手打一次轻量心跳，下次刷新大概率已热
      if (ctx && ctx.waitUntil) {
        const warm = new URL("/api/warm", UPSTREAM);
        withSharecode(warm, env.SHARECODE);
        ctx.waitUntil(
          fetchWithTimeout(warm.toString(), {
            method: "POST",
            headers: { "user-agent": "sciagent-wake/1.0" },
          }, 15000).catch(() => null),
        );
      }
      console.log(`[proxy] 上游不可达，返回唤醒页：${lastErr && lastErr.message}`);
      return wakingPage();
    }

    // 静态资源回源成功后写边缘缓存；前端 URL 带 ?v=，改版自动换 key
    if (isStatic && resp.ok) {
      const wrapped = mark(resp, {
        "cache-control": "public, max-age=86400",
        "x-edge": "miss",
      });
      await caches.default.put(
        new Request(dst.toString(), { method: "GET" }),
        wrapped.clone(),
      );
      return wrapped;
    }

    // API / HTML / SSE 一律 no-store，且不能删 body -stream 的流式语义
    const out = mark(resp, { "cache-control": "no-store" });
    out.headers.delete("content-encoding");
    return out;
  },

  /** Cron Trigger：POST 轻量心跳，不烧 token（GET /warm 才会真预热） */
  async scheduled(event, env, ctx) {
    const url = new URL("/api/warm", UPSTREAM);
    withSharecode(url, env.SHARECODE);
    const t0 = Date.now();
    try {
      const r = await fetchWithTimeout(
        url.toString(),
        {
          method: "POST",
          headers: {
            "user-agent": "sciagent-keepalive/1.0",
            accept: "application/json",
          },
        },
        25000,
      );
      const body = await r.text();
      console.log(`[warm] ${r.status} ${Date.now() - t0}ms ${body.slice(0, 200)}`);
    } catch (err) {
      console.log(`[warm] 失败 ${Date.now() - t0}ms ${err.message}`);
    }
  },
};
