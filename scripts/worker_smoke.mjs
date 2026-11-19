/**
 * cloudflare_worker.js 的本地冒烟测试（不联网、不需要 Cloudflare 账号）。
 *
 * Worker 代码是要手动粘贴到 Cloudflare 控制台的，粘错一个字就得从头排查，
 * 所以这里先在 Node 里把 fetch / caches 打桩，验证三件事：
 *   1. 访客 URL 没带 sharecode 时，回源地址被自动补上
 *   2. 已经带 sharecode 时不重复添加
 *   3. 静态资源第二次命中边缘缓存（不回源）
 *
 * 运行：node scripts/worker_smoke.mjs
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const src = readFileSync(join(root, 'ops', 'cloudflare', 'worker.js'), 'utf8');

// 把 export default {...} 改成模块内的默认导出变量，便于动态求值
const mod = await import('data:text/javascript;base64,' + Buffer.from(src).toString('base64'));
const worker = mod.default;
const ENV = { SHARECODE: 'CHBCOXLVVO' };

const calls = [];
const store = new Map();

globalThis.fetch = async (url, init = {}) => {
  calls.push({ url: String(url), method: init.method || 'GET' });
  // 如实模拟平台行为：每个响应都带 __wb_rsc cookie。
  // 之前这里返回的是"干净"响应，所以测试一直通过，而线上 x-edge 永远 miss
  // ——真正的 Cloudflare Cache API 拒绝存储带 Set-Cookie 的响应。
  return new Response('body', {
    status: 200,
    headers: {
      'content-type': 'text/plain',
      'set-cookie': '__wb_rsc=abc123; Path=/; HttpOnly; Secure',
    },
  });
};

globalThis.caches = {
  default: {
    async match(req) {
      const hit = store.get(req.url);
      return hit ? hit.clone() : undefined;
    },
    async put(req, res) {
      // Cloudflare Cache API 的真实约束：带 Set-Cookie 的响应不予缓存
      if (res.headers.get('set-cookie')) {
        throw new Error('Cannot cache a response with Set-Cookie');
      }
      store.set(req.url, res.clone());
    },
  },
};

let failed = 0;
const check = (name, cond, extra = '') => {
  console.log(`${cond ? 'PASS' : 'FAIL'}  ${name}${extra ? '  ' + extra : ''}`);
  if (!cond) failed += 1;
};

// 1. 普通接口请求：应补 sharecode
calls.length = 0;
await worker.fetch(new Request('https://sciagent.zp-avatar.cn/api/documents'), ENV);
const u1 = calls[0]?.url || '';
check('接口请求补 sharecode', u1.includes('sharecode=CHBCOXLVVO'), u1);
check('回源域名正确', u1.startsWith('https://sciagent-research.app.workbuddy.host/'), '');
check('路径未被改写', u1.includes('/api/documents'), '');

// 2. 已带 sharecode：不重复加
calls.length = 0;
await worker.fetch(new Request('https://sciagent.zp-avatar.cn/api/documents?sharecode=OTHER'), ENV);
const u2 = calls[0]?.url || '';
check('已有 sharecode 不覆盖', u2.includes('sharecode=OTHER') && !u2.includes('CHBCOXLVVO'), u2);

// 3. 其它参数保留
calls.length = 0;
await worker.fetch(new Request('https://sciagent.zp-avatar.cn/api/documents/d1/page/2.png?dpi=150'), ENV);
const u3 = calls[0]?.url || '';
check('原有参数保留', u3.includes('dpi=150'), u3);
check('仍补 sharecode', u3.includes('sharecode=CHBCOXLVVO'), '');

// 4. 静态资源走边缘缓存：第一次 miss，第二次 hit 不回源
calls.length = 0;
const staticResp = await worker.fetch(
  new Request('https://sciagent.zp-avatar.cn/static/app.js?v=65'), ENV);
check('静态资源首次回源并缓存',
  staticResp.headers.get('cache-control') === 'public, max-age=86400',
  staticResp.headers.get('cache-control') || '(空)');
check('静态资源标 x-edge miss',
  staticResp.headers.get('x-edge') === 'miss',
  staticResp.headers.get('x-edge') || '(空)');
check('Worker 自定义头生效',
  staticResp.headers.get('x-sciagent-worker') === 'sci-worker-20261119.2',
  staticResp.headers.get('x-sciagent-worker') || '(空)');

calls.length = 0;
const staticHit = await worker.fetch(
  new Request('https://sciagent.zp-avatar.cn/static/app.js?v=65'), ENV);
check('静态资源第二次命中缓存，不回源',
  calls.length === 0 && staticHit.headers.get('x-edge') === 'hit',
  `calls=${calls.length} x-edge=${staticHit.headers.get('x-edge')}`);
check('返回给浏览器的响应保留 set-cookie',
  !!staticResp.headers.get('set-cookie'),
  staticResp.headers.get('set-cookie') || '(空)');
check('写入缓存的副本已剔除 set-cookie（否则 Cache API 拒绝存储）',
  [...store.values()].every((r) => !r.headers.get('set-cookie')),
  `缓存条目 ${store.size} 条`);

// 5. HEAD 不能污染 GET 缓存：HEAD 响应没有 body，若用 GET 的键写进去，
//    后续真正的 GET 会命中空内容 → 页面白屏
store.clear();
calls.length = 0;
await worker.fetch(
  new Request('https://sciagent.zp-avatar.cn/static/head-probe.js?v=1', { method: 'HEAD' }), ENV);
check('HEAD 请求不写缓存', store.size === 0, `缓存条目 ${store.size}`);

// 6. 首页 HTML 也走边缘缓存，但返回给浏览器的那份仍是 no-cache
store.clear();
calls.length = 0;
const html1 = await worker.fetch(new Request('https://sciagent.zp-avatar.cn/'), ENV);
check('HTML 首次回源标 x-edge miss',
  html1.headers.get('x-edge') === 'miss', html1.headers.get('x-edge') || '(空)');
check('HTML 返回浏览器侧为 no-cache',
  (html1.headers.get('cache-control') || '').includes('no-cache'),
  html1.headers.get('cache-control') || '(空)');
calls.length = 0;
const html2 = await worker.fetch(new Request('https://sciagent.zp-avatar.cn/'), ENV);
check('HTML 第二次命中边缘，不回源',
  calls.length === 0 && html2.headers.get('x-edge') === 'hit',
  `calls=${calls.length} x-edge=${html2.headers.get('x-edge')}`);

// 7. API 必须 no-store，不能被边缘缓存（否则 SSE 逐字输出会整段蹦出来）
calls.length = 0;
const apiResp = await worker.fetch(
  new Request('https://sciagent.zp-avatar.cn/api/documents'), ENV);
check('API 响应标 no-store',
  apiResp.headers.get('cache-control') === 'no-store',
  apiResp.headers.get('cache-control') || '(空)');
check('不透传 content-encoding',
  !apiResp.headers.get('content-encoding'),
  apiResp.headers.get('content-encoding') || '(无)');

// 6. POST 带 body 不被吞
calls.length = 0;
await worker.fetch(
  new Request('https://sciagent.zp-avatar.cn/api/chat', {
    method: 'POST',
    body: JSON.stringify({ question: 'x' }),
    headers: { 'content-type': 'application/json' },
  }),
  ENV,
);
check('POST 保留方法', calls[0]?.method === 'POST', calls[0]?.method || '');
check('POST 也补 sharecode', (calls[0]?.url || '').includes('sharecode='), '');

// 7. 保活打的是 POST /api/warm（不是会烧 token 的 GET）
calls.length = 0;
const waits = [];
await worker.scheduled({}, ENV, { waitUntil: (p) => waits.push(p) });
await Promise.all(waits);
check('保活命中 /api/warm', (calls[0]?.url || '').includes('/api/warm'), calls[0]?.url || '');
check('保活用 POST 轻量心跳', calls[0]?.method === 'POST', calls[0]?.method || '');

console.log(failed ? `\n${failed} 项失败` : '\n全部通过');
process.exit(failed ? 1 : 0);
