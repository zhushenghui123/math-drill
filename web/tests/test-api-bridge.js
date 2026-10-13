/* 存储桥 web/js/api.js 的自测（BOUNDARY §3③「新增」：511 项对最该改的层零覆盖）
 *
 * 覆盖 T4 的三处硬接缝：
 *   ① judge() 只发 POST /api/judge，且**前端不做任何比对**（只信服务端 correct）
 *   ② save() 去抖后 PUT /api/state，带 base_version（ADR-002 的版本仲裁前提）
 *   ③ 409 冲突 → 采用服务端最新版本号重放一次（§3.5）
 *   ④ loadCached()/clear() 仍是"唯一存储触点"，且键名不变（旧存档不丢）
 */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const API = path.join(__dirname, '..', 'js', 'api.js');
const src = fs.readFileSync(API, 'utf8');

let pass = 0, fail = 0;
function ok(label, cond, extra) {
  if (cond) { pass++; console.log('  ✓ ' + label + (extra ? '  ' + extra : '')); }
  else { fail++; console.log('  ✗ ' + label + (extra ? '  ' + extra : '')); }
}

function makeEnv() {
  const store = {};
  const calls = [];
  const localStorage = {
    getItem: k => (store[k] === undefined ? null : store[k]),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: k => { delete store[k]; }
  };
  const timers = [];
  const win = {
    navigator: { userAgent: 'Mozilla/5.0 (iPhone)' },
    localStorage,
    setTimeout: (fn) => { timers.push(fn); return timers.length; },
    clearTimeout: () => {},
    fetch: (url, opt) => {
      calls.push({ url, opt: opt || {} });
      const preset = win.__responses.shift() || { status: 200, body: {} };
      return Promise.resolve({
        status: preset.status,
        text: () => Promise.resolve(JSON.stringify(preset.body || {}))
      });
    },
    __responses: [],
    __flush: () => { const t = timers.splice(0); t.forEach(fn => fn()); }
  };
  const ctx = vm.createContext({ window: win, Promise, Date, JSON, Object, String, console });
  vm.runInContext(src, ctx, { filename: API });
  return { win, calls };
}

console.log('\n=== web/js/api.js 存储桥 ===');

(async function run() {
  // ① judge：只发 POST /api/judge，不回退到本地比对
  {
    const { win, calls } = makeEnv();
    win.__responses.push({ status: 200, body: { verdict: 'server_true', correct: true } });
    const r = await win.MDStore.judge('q1', '  -3  ');
    ok('judge() 打到 /api/judge', calls.length === 1 && calls[0].url === '/api/judge',
       JSON.stringify(calls.map(c => c.url)));
    ok('judge() 用 POST + JSON', calls[0].opt.method === 'POST' &&
       /application\/json/.test(calls[0].opt.headers['Content-Type']));
    const sent = JSON.parse(calls[0].opt.body);
    ok('judge() 上传 qid/raw_answer/device', sent.qid === 'q1' && sent.raw_answer === '  -3  ' &&
       sent.device === 'phone', JSON.stringify(sent));
    ok('judge() 返回服务端结论', r && r.correct === true);
  }

  // ② 服务端说 false 就是 false（前端没有"自己算一遍"的余地）
  {
    const { win } = makeEnv();
    win.__responses.push({ status: 200, body: { verdict: 'server_false', correct: false } });
    const r = await win.MDStore.judge('q1', '1');
    ok('judge() 服务端判 false 时前端照单全收', r.correct === false);
  }

  // ③ save：去抖后 PUT，带 base_version；不立即发请求（省流量、防抖）
  {
    const { win, calls } = makeEnv();
    win.__responses.push({ status: 200, body: { server_version: 7 } });
    win.MDStore.save({ cards: { a: 1 } });
    ok('save() 先写本地缓存（离线可用）', !!win.localStorage.getItem('kaoyan_math_tutor_v1'));
    ok('save() 去抖期间不发请求', calls.length === 0);
    win.__flush();
    await new Promise(res => setImmediate(res));
    ok('去抖后发 PUT /api/state', calls.length === 1 && calls[0].opt.method === 'PUT');
    const sent = JSON.parse(calls[0].opt.body);
    ok('PUT 带 base_version', sent.base_version === 0, JSON.stringify(sent.base_version));
  ok('PUT 带 data', sent.data && sent.data.cards && sent.data.cards.a === 1);
  }

  // ③b 合并契约（ADR-028）：**时间戳由客户端盖** —— 服务端 newer-wins 全靠它；
  //     漏盖的后果实测过：某个段首推之后永远不再更新（浏览器进度冻结 26 天）
  {
    const { win, calls } = makeEnv();
    win.MDStore.save({ cards: { a: 1 }, daily: { date: '2026-10-13' }, list: [1, 2] });
    win.__flush();
    await new Promise(res => setImmediate(res));
    const sent = JSON.parse(calls[0].opt.body);
    ok('缺 updated_at 的段会被补上时间戳（部署前这里一个都没有）',
       typeof sent.data.cards.updated_at === 'number' && typeof sent.data.daily.updated_at === 'number');
    ok('同一份 PUT 里所有段共用同一个时间戳（避免段间乱序）',
       sent.data.cards.updated_at === sent.data.daily.updated_at);
    ok('数组段原样透传（不给数组塞 updated_at）',
       Array.isArray(sent.data.list) && sent.data.list.length === 2);
  }
  {
    const { win, calls } = makeEnv();
    win.MDStore.save({ daily: { date: '2026-10-13', updated_at: 12345 } });
    win.__flush();
    await new Promise(res => setImmediate(res));
    const sent = JSON.parse(calls[0].opt.body);
    ok('调用方自带的时间戳被尊重（只补缺、不覆盖）', sent.data.daily.updated_at === 12345);
  }

  // ④ 409 冲突：采用服务端版本号后重放一次
  {
    const { win, calls } = makeEnv();
    win.__responses.push({ status: 409, body: { error: 'conflict', latest: { server_version: 9 } } });
    win.__responses.push({ status: 200, body: { server_version: 10 } });
    win.MDStore.save({ daily: { updated_at: 1 } });
    win.__flush();
    await new Promise(res => setImmediate(res));
    await new Promise(res => setImmediate(res));
    ok('409 后重放一次', calls.length === 2, JSON.stringify(calls.map(c => c.opt.method)));
    ok('重放用服务端最新版本号', JSON.parse(calls[1].opt.body).base_version === 9);
  }

  // ⑤ 触点：loadCached / clear 仍是唯三之一，键名不变
  {
    const { win } = makeEnv();
    ok('loadCached() 空缓存返回 null', win.MDStore.loadCached() === null);
    win.localStorage.setItem('kaoyan_math_tutor_v1', JSON.stringify({ x: 1 }));
    const got = win.MDStore.loadCached();
    ok('loadCached() 读同一个键（旧存档不丢）', got && got.x === 1);
    win.MDStore.clear();
    ok('clear() 清掉缓存', win.localStorage.getItem('kaoyan_math_tutor_v1') === null);
  }

  // ⑥ bootstrap：服务端有数据时以服务端为准
  {
    const { win } = makeEnv();
    win.localStorage.setItem('kaoyan_math_tutor_v1', JSON.stringify({ from: 'local' }));
    win.__responses.push({ status: 200, body: { server_version: 3, data: { from: 'server' } } });
    const r = await win.MDStore.bootstrap();
    ok('bootstrap 认服务端为真相源', r.source === 'server' && r.data.from === 'server');
    ok('bootstrap 覆盖本地缓存', win.MDStore.loadCached().from === 'server');
  }

  // ⑦ 题库：由服务端提供（BOUNDARY §0 替换 data-questions.js）
  {
    const { win, calls } = makeEnv();
    win.__responses.push({ status: 200, body: { questions: [{ id: 'q1', kid: 'l1n1' }] } });
    const qs = await win.MDStore.loadQuestions();
    ok('loadQuestions() 打到 /api/daily', calls[0].url === '/api/daily' && calls[0].opt.method === 'GET');
    ok('loadQuestions() 返回题目数组', Array.isArray(qs) && qs.length === 1 && qs[0].id === 'q1');
  }

  // ⑥b 服务端段**缺 updated_at** ⇒ 它是"自首推后就没更新过"的陈旧副本（ADR-028 的事故现场）：
  //     本机缓存反而更可信 —— 不许拿它把本机进度盖掉，要把本机那份推上去
  {
    const { win, calls } = makeEnv();
    win.localStorage.setItem('kaoyan_math_tutor_v1',
      JSON.stringify({ daily: { date: '2026-10-13', quizDoneIds: ['q1', 'q2'] } }));
    win.__responses.push({ status: 200, body: { server_version: 9,
      data: { daily: { date: '2026-09-17', quizDoneIds: [] } } } });   // 服务端那份：陈旧且无时间戳
    win.__responses.push({ status: 200, body: { server_version: 10 } }); // push 的响应
    const r = await win.MDStore.bootstrap();
    ok('陈旧的服务端段没有盖掉本机进度', r.data.daily.quizDoneIds.length === 2,
       JSON.stringify(r.data.daily));
    win.__flush();
    await new Promise(res => setImmediate(res));
    const put = calls.filter(c => c.opt.method === 'PUT')[0];
    const sent = put ? JSON.parse(put.opt.body) : {};
    ok('把本机那份推回服务端并盖上时间戳',
       sent.data && sent.data.daily && sent.data.daily.updated_at > 0 &&
       sent.data.daily.quizDoneIds.length === 2);
  }
  {
    const { win } = makeEnv();
    win.__responses.push({ status: 401, body: { error: 'unauthorized' } });
    let threw = null;
    try { await win.MDStore.loadQuestions(); } catch (e) { threw = e; }
    ok('未登录时 loadQuestions() 抛错（交给 UI 提示去 /setup）', !!threw && threw.code === 'unauthorized');
  }

  // ⑧ 题库浏览（ADR-017）：走模块路由 /m/qbank/*，**不是新端点**；筛选参数拼进查询串
  {
    const { win, calls } = makeEnv();
    win.__responses.push({ status: 200, body: { subjects: [], items: [], counts: {} } });
    await win.MDStore.qbankList({ subject: 'linear', kid: 'l1n1', done: false, limit: 80 });
    ok('qbankList() 打到 /m/qbank/list',
       calls[0].url === '/m/qbank/list?subject=linear&kid=l1n1&done=false&limit=80',
       calls[0].url);
    ok('qbankList() 用 GET', calls[0].opt.method === 'GET');
    ok('done=false 传的是字符串 "false"（服务端按字符串解析，不吃 bool("false") 这个坑）',
       /done=false/.test(calls[0].url));
  }
  {
    // 回归（2026-09-21 实测抓到的 bug）：**chapter（题目类型）必须真的拼进查询串**。
    // 曾经这里逐条 if 拼参数、漏了 chapter ⇒ 点「矩阵」发出去的是"整个线性代数"，
    // 空类型打开后显示的是行列式的题。现在改为 opts 全量透传，这条断言盯着它。
    const { win, calls } = makeEnv();
    win.__responses.push({ status: 200, body: { subjects: [], groups: [], items: [], counts: {} } });
    await win.MDStore.qbankList({ subject: 'linear', chapter: '第九章 矩阵', limit: 80 });
    ok('qbankList() 把 chapter 也带上（空类型才不会串到别的类型）',
       calls[0].url.indexOf('chapter=' + encodeURIComponent('第九章 矩阵')) > 0, calls[0].url);
  }
  {
    const { win, calls } = makeEnv();
    win.__responses.push({ status: 200, body: { question: { qid: 'q1' } } });
    await win.MDStore.qbankDetail('imp.tjq1.s1-6.q1-3');
    ok('qbankDetail() 打到 /m/qbank/detail?qid=…',
       calls[0].url === '/m/qbank/detail?qid=imp.tjq1.s1-6.q1-3', calls[0].url);
  }
  {
    const { win } = makeEnv();
    win.__responses.push({ status: 404, body: { error: 'no_such_rpc', message: '未知题目' } });
    let threw = null;
    try { await win.MDStore.qbankDetail('nope'); } catch (e) { threw = e; }
    ok('qbank 失败时抛带 code 的 Error（调用方只认这一种形状）',
       !!threw && threw.code === 'no_such_rpc' && threw.status === 404);
  }

  console.log('');
  if (fail) {
    console.log('❌ 有失败：' + (pass + fail) + ' 项，失败 ' + fail);
    process.exit(1);
  }
  console.log('✅ 全部通过：' + pass + ' 项');
})();
