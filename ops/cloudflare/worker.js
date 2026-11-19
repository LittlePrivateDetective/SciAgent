/**
 * SciAgent 演示实例 —— Cloudflare Worker 反向代理 + 静态缓存 + 定时保活
 *
 * 部署方式（Cloudflare 控制台，和 EchoMirror 面试助手同一套流程）：
 *   Workers & Pages → 选中 sciagent-proxy → 编辑代码 → 全选粘贴本文件 → Deploy
 *   → Settings → Variables：加 SHARECODE = <你的分享码>（明文即可）
 *   → Settings → Trigger events → Cron Triggers：添加每 5 分钟一条
 *      （表达式见本文件末尾的单行注释——不能写在这里，
 *        注释块里出现「星号斜杠」会提前闭合注释、整份代码语法错误，
 *        之前就是这一行导致 Cloudflare 部署失败、线上一直跑旧版）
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
 *   - 增加 12s 超时 + 重试一次 + 自愈唤醒页：上游冷启动偶发 >100s，
 *     不能把 Cloudflare 的全英文 504 直接丢给评委。
 *
 * 怎么确认新版已生效：
 *   curl -I https://sciagent.zp-avatar.cn/ | grep -i x-sciagent-worker
 *   应看到 x-sciagent-worker: sci-worker-20261119.2
 */

const UPSTREAM = "https://sciagent-research.app.workbuddy.host";
const WORKER_TAG = "sci-worker-20261119.2";

/** 单次尝试上限。两次加起来仍远低于 Cloudflare 的 100 秒边缘超时。
 *  从 20 s 降到 12 s：实测热态 0.6–4 s，冷唤醒 15–100 s。给 20 s 的结果是
 *  "冷启动 15.8 s 勉强挤进去、深度休眠 100 s 时用户白盯 40 s"，两头都不讨好。
 *  12 s 超时后立刻给唤醒页并 3 s 自动刷新，全程有反馈，而热态一次就过。 */
const TIMEOUT_GET_MS = 12000;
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
<meta http-equiv="refresh" content="3" />
<title>SciAgent · 正在唤醒实例</title>
<style>
  /* 与主站同一套浅色配色：深色页会让"正在唤醒"看起来像个错误页 */
  :root { color-scheme: light; }
  body { margin:0; min-height:100dvh; display:grid; place-items:center;
         font:16px/1.7 system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
         background:#f5f6f8; color:#1f2937; }
  .box { max-width:520px; padding:40px 32px; text-align:center; }
  .logo { width:44px; height:44px; margin:0 auto 18px; border-radius:11px;
          background:linear-gradient(135deg,#3b82f6,#6366f1); color:#fff;
          font-size:15px; font-weight:700; display:grid; place-items:center; }
  h1 { font-size:22px; margin:0 0 12px; font-weight:600; }
  p { margin:8px 0; color:#6b7280; }
  .bar { height:3px; width:180px; margin:26px auto 0; border-radius:2px;
         background:#e5e7eb; overflow:hidden; }
  .bar i { display:block; height:100%; width:40%; border-radius:2px;
           background:#3b82f6; animation:run 1.4s ease-in-out infinite; }
  @keyframes run { 0%{transform:translateX(-100%)} 100%{transform:translateX(250%)} }
  a { color:#2563eb; }
</style>
</head>
<body>
  <div class="box">
    <div class="logo">Sci</div>
    <h1>正在唤醒演示实例</h1>
    <p>这个实例为省资源会休眠，唤醒通常十几秒，偶尔需要一分钟。</p>
    <p>页面每 3 秒自动重试，不用手动刷新。</p>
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
      "retry-after": "3",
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
    const isGet = request.method === "GET";
    // 只给 GET 做缓存读写。HEAD 的响应没有 body，若拿它去写 GET 的缓存键，
    // 后续真正的 GET 命中后就会拿到空内容——页面白屏，且极难查。
    const isStatic = isGet && CACHEABLE.test(src.pathname);
    // 首页 HTML 也进边缘缓存。它本身只是一份静态文件，但每次回源要走
    // Cloudflare → 腾讯云 CLB → 容器，实测 2–3.6 s；命中边缘后 0.2 s 内返回。
    // 给 60 s TTL：改完前端最多 60 s 就能拿到新版本，而浏览器侧仍是 no-cache，
    // 所以不会出现"改了 HTML 但用户一直看旧页面"的经典问题。
    const isHtml = isGet && (src.pathname === "/" || src.pathname === "/index.html");
    const useCache = isStatic || isHtml;
    const init = {
      method: request.method,
      headers,
      body: isRead ? undefined : request.body,
      redirect: "follow",
    };

    // 命中边缘缓存直接返回，不打扰源站
    if (useCache) {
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

    // 回源成功后写边缘缓存；前端 URL 带 ?v=，改版自动换 key
    if (useCache && resp.ok) {
      // 必须先把 body 整体读出来：resp.body 是流，只能消费一次，
      // 而这里要产出两份——一份给浏览器、一份写进边缘缓存。
      const body = await resp.arrayBuffer();
      const base = new Headers(resp.headers);
      // 返回给浏览器：HTML 保持 no-cache（每次问边缘），静态资源可长缓存
      base.set("cache-control", isHtml ? "no-cache, must-revalidate" : "public, max-age=86400");
      base.set("x-sciagent-worker", WORKER_TAG);
      base.set("x-edge", "miss");

      // 写进边缘的那份：HTML 只给 60 s，静态资源给一天
      const cacheHeaders = new Headers(base);
      cacheHeaders.set("cache-control", isHtml ? "public, max-age=60" : "public, max-age=86400");
      // 为什么不能直接 clone 后 put：
      //   平台给每个响应都塞了 Set-Cookie: __wb_rsc=…，而 Cache API 会
      //   拒绝存储带 Set-Cookie 的响应（静默失败）。结果是 x-edge 永远是
      //   miss、9 个静态资源每次都回源，白等 2–3 秒。
      //   写缓存的副本去掉 Set-Cookie；返回给浏览器的原样保留，cookie 照常下发。
      cacheHeaders.delete("set-cookie");
      try {
        await caches.default.put(
          new Request(dst.toString(), { method: "GET" }),
          new Response(body, { status: resp.status, headers: cacheHeaders }),
        );
      } catch (err) {
        console.log(`[cache] put 失败：${err.message}`);
      }
      return new Response(body, { status: resp.status, headers: base });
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

// Cron Triggers 请填这一行（复制引号里的内容，Cloudflare 控制台是 5 段格式）：
// "*/5 * * * *"   → 每 5 分钟唤醒一次
// 这里用行注释是刻意的：写进上面的块注释会让其中的「星号斜杠」提前闭合注释。
