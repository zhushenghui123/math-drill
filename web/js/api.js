/* web/js/api.js —— **唯一的存储交互桥 + judge 客户端**（ADR-002 / BOUNDARY §1）
 *
 * 纪律（改它就等于改了全站数据流，动手前先看 docs/BOUNDARY.md §1）：
 *   ① 本文件是**唯一**允许发起 HTTP 的地方；其它 js 不许直接 fetch/XHR
 *   ② localStorage 只作**本地缓存**（离线可用），服务端 blob 才是同步真相源
 *   ③ 判定一律 POST /api/judge —— 前端不再有任何比对逻辑（JUDGE_CONTRACT I1）
 *   ④ 不得新增第二个端口 / 第二个网关（ARCHITECTURE §11.5）
 *
 * 题库窗口（ADR-017，已落地）：`/m/qbank/*` 的薄封装在文件末尾：
 *   qbankList({subject, kid, done, limit}) → GET /m/qbank/list
 *   qbankDetail(qid)                       → GET /m/qbank/detail
 * ⚠️ 这两条**不是新端点**：它们是模块路由 `/m/<模块>/<rpc>`（端点集合仍是五个）；
 *    服务端**不回 answer/analysis**，所以这里也没有"要答案"的方法。
 */
(function (root) {
  'use strict';

  var DB_KEY = 'kaoyan_math_tutor_v1';   // 沿用旧存档键名：改了就等于丢掉用户旧进度
  var DEBOUNCE_MS = 800;

  //: `/api/daily` 最近一次的「题单来源」与题号顺序（ADR-027）——控制台据此决定当天题单以谁为准。
  var lastDaily = { plan: null, ids: [] };

  var state = {
    version: 0,        // 与服务端 server_version 对齐
    pending: false,    // 有本地改动还没推上去
    online: true,      // 最近一次请求是否成功
    lastError: null,
    lastSync: 0
  };
  var listeners = [];
  var timer = null;

  function status() {
    return {
      version: state.version, pending: state.pending, online: state.online,
      lastError: state.lastError, lastSync: state.lastSync
    };
  }

  function notify() {
    var s = status();
    for (var i = 0; i < listeners.length; i++) {
      try { listeners[i](s); } catch (e) { /* 监听者自己出错不该影响同步 */ }
    }
  }

  function device() {
    var ua = (root.navigator && root.navigator.userAgent) || '';
    if (/iPad|Tablet/i.test(ua)) return 'tablet';
    if (/Mobile|Android|iPhone/i.test(ua)) return 'phone';
    return 'desktop';
  }

  function readCache() {
    try {
      var raw = root.localStorage ? root.localStorage.getItem(DB_KEY) : null;
      return raw ? JSON.parse(raw) : null;
    } catch (e) { return null; }
  }

  function writeCache(data) {
    try {
      if (root.localStorage) root.localStorage.setItem(DB_KEY, JSON.stringify(data));
    } catch (e) { /* 存储满等异常忽略：下次同步仍能把服务端版本带回来 */ }
  }

  function request(method, url, body) {
    if (typeof root.fetch !== 'function') {
      return Promise.reject(new Error('当前环境不支持 fetch（file:// 直接打开时属正常，需经服务端访问）'));
    }
    var opt = { method: method, credentials: 'same-origin', headers: {} };
    if (body !== undefined) {
      opt.headers['Content-Type'] = 'application/json';
      opt.body = JSON.stringify(body);
    }
    return root.fetch(url, opt).then(function (r) {
      state.online = true;
      return r.text().then(function (txt) {
        var data = {};
        try { data = txt ? JSON.parse(txt) : {}; } catch (e) { data = { _raw: txt }; }
        return { status: r.status, data: data };
      });
    }, function (err) {
      state.online = false;
      state.lastError = String((err && err.message) || err);
      notify();
      throw err;
    });
  }

  /* 契约（contracts/blob_merge.md）：可变段按 `updated_at` newer-wins，而**时间戳由客户端负责盖**。
     ⚠️ 这里曾经一个都不盖（全仓 `web/` 里 `updated_at` 零命中）⇒ 服务端两端都是 0 时会丢弃写入方，
     浏览器侧的进度（卡片 / 打卡 / 每日练 / 成就 / 卡组）自 09-17 起**再没进过服务器**，
     而状态灯一路报"已同步 vN"（每个 PUT 都 200、版本号还在涨，409 冲突检测因此永不触发）。
     同一份 PUT 里所有段共用**一个**时间戳，避免段间乱序。 */
  function stampSections(data) {
    var now = Date.now();
    var out = {};
    Object.keys(data || {}).forEach(function (k) {
      var v = data[k];
      if (v && typeof v === 'object' && !Array.isArray(v)) {
        var copy = {};
        Object.keys(v).forEach(function (kk) { copy[kk] = v[kk]; });
        // 只在**缺**的时候补：调用方若自己带了时间戳（迁移/特殊场景），尊重它。
        if (typeof copy.updated_at !== 'number') copy.updated_at = now;
        out[k] = copy;
      } else {
        out[k] = v;
      }
    });
    return out;
  }

  function push(data) {
    state.pending = true;
    notify();
    var payload = stampSections(data);
    return request('PUT', '/api/state', { base_version: state.version, data: payload })
      .then(function (r) {
        if (r.status === 200 && r.data && typeof r.data.server_version === 'number') {
          state.version = r.data.server_version;
          state.pending = false;
          state.lastSync = Date.now();
          notify();
          return r.data;
        }
        if (r.status === 409) {
          // 版本冲突（§3.5）：采用服务端版本号后重放一次，服务端按 newer-wins 合并
          var latest = (r.data && r.data.latest) || {};
          if (typeof latest.server_version === 'number') state.version = latest.server_version;
          notify();
          return request('PUT', '/api/state', { base_version: state.version, data: payload })
            .then(function (r2) {
              if (r2.status === 200) {
                state.version = r2.data.server_version;
                state.pending = false;
                state.lastSync = Date.now();
              }
              notify();
              return r2.data;
            });
        }
        if (r.status === 401) {
          state.online = false;
          state.lastError = '未登录（缺会话 cookie）——先访问 /setup?t=<token>';
        }
        notify();
        return r.data;
      });
  }

  var MDStore = {
    DB_KEY: DB_KEY,

    /* 同步读缓存：app.js 的 load() 启动时同步调用（离线也要能打开） */
    loadCached: readCache,

    /* 同步入口：45 个 save() 调用点走这里（签名不变），内部去抖推送 */
    save: function (data) {
      writeCache(data);
      state.pending = true;
      notify();
      if (timer) root.clearTimeout(timer);
      timer = root.setTimeout(function () { timer = null; push(data); }, DEBOUNCE_MS);
    },

    /* 清档（对应原来第三处 localStorage.removeItem） */
    clear: function () {
      try { if (root.localStorage) root.localStorage.removeItem(DB_KEY); } catch (e) { /* 忽略 */ }
      state.version = 0;
      state.pending = false;
      notify();
    },

    /* 启动时与服务端对账：服务端有数据 → 它就是真相源（覆盖本地缓存） */
    bootstrap: function () {
      return request('GET', '/api/state').then(function (r) {
        if (r.status !== 200 || !r.data || typeof r.data.server_version !== 'number') {
          if (r.status === 401) {
            state.online = false;
            state.lastError = '未登录（缺会话 cookie）——先访问 /setup?t=<token>';
            notify();
          }
          return { source: 'cache', data: readCache() };
        }
        state.version = r.data.server_version;
        var serverData = r.data.data || {};
        if (Object.keys(serverData).length > 0) {
          // ADR-028 决策 4：服务端段**缺 `updated_at`** ⇒ 它自"首次推送"之后就没再更新过
          // （那正是实测冻结 26 天的现场）⇒ 本机缓存反而更可信：保留本机那份、推上去，
          // 而不是拿陈旧的服务端副本把本机覆盖掉。服务端段**带**时间戳时照旧以它为准。
          var local = readCache() || {};
          var merged = {};
          var resurrect = false;
          Object.keys(serverData).forEach(function (k) { merged[k] = serverData[k]; });
          Object.keys(local).forEach(function (k) {
            var s = serverData[k], l = local[k];
            if (!s) { merged[k] = l; resurrect = true; return; }
            var sTs = (s && typeof s === 'object' && typeof s.updated_at === 'number') ? s.updated_at : 0;
            if (sTs === 0 && l && typeof l === 'object' && !Array.isArray(l)) {
              merged[k] = l;
              resurrect = true;
            }
          });
          writeCache(merged);
          state.lastSync = Date.now();
          if (resurrect) {
            push(merged);            // 把本机那份推上去（push 会给每个段补 updated_at）
          } else {
            state.pending = false;
            notify();
          }
          return { source: 'server', data: merged };
        }
        var local = readCache();
        if (local) push(local);      // 服务端还空、本地有 → 首次上云
        return { source: 'cache', data: local };
      });
    },

    /* 判定：唯一入口（前端不做任何比对） */
    judge: function (qid, rawAnswer, opts) {
      opts = opts || {};
      var payload = {
        qid: qid,
        raw_answer: String(rawAnswer == null ? '' : rawAnswer),
        device: device()
      };
      if (opts.userMs != null) payload.user_ms = opts.userMs;
      return request('POST', '/api/judge', payload).then(function (r) {
        if (r.status === 200) return r.data;
        var err = new Error((r.data && (r.data.message || r.data.error)) || ('判定失败 HTTP ' + r.status));
        err.code = r.data && r.data.error;
        err.response = r.data;
        throw err;
      });
    },

    /* 题库：一律由服务端提供（BOUNDARY §0：data-questions.js 已替换为服务端载入）。
       离线/未登录时抛出——调用方（app.js）据此提示去 /setup 拿 cookie。 */
    loadQuestions: function () {
      return request('GET', '/api/daily').then(function (r) {
        if (r.status === 200 && r.data && Array.isArray(r.data.questions)) {
          lastDaily = {
            plan: r.data.plan || null,
            ids: r.data.questions.map(function (q) { return String(q.id); }),
          };
          return r.data.questions;
        }
        var err = new Error((r.data && (r.data.message || r.data.error)) ||
                            ('题库拉取失败 HTTP ' + r.status));
        err.code = r.data && r.data.error;
        throw err;
      });
    },

    /* 当天题单的**来源**（ADR-027）：`{active, revision, count, rationale}`；还没拉到过 = null。
       `active` 为真 ⇒ 今天这份题单是 **agent 排的**，控制台照它来；否则是兜底的"临时题单"。 */
    dailyPlan: function () { return lastDaily.plan },

    /* 服务端给的当天题号，**顺序即题单顺序** —— plan 生效时控制台直接照抄，不自己再抽一次。 */
    dailyIds: function () { return lastDaily.ids.slice() },

    /* 题库浏览（ADR-017）：栏目页与题目详情页的数据源。
       ⚠️ 服务端**永不回答案与解析**（列白名单在 core/store.py 的 _VIEW_COLS），
          所以这里拿到的东西可以放心直接渲染。 */
    qbankList: function (opts) {
      opts = opts || {};
      var qs = [];
      // ⚠️ **不写死参数白名单**：调用的 opts 全量透传。曾经这里逐条 if 拼参数，
      // 服务端加了 `chapter`（题目类型）过滤而这里忘了加 ⇒ 点「矩阵」发出去的还是
      // "整个线性代数"，页面显示的是行列式的题（2026-09-21 决策人实测抓到）。
      // 透传后：服务端支持什么就传什么，漏参数这件事从"靠记性"变成"不会发生"。
      Object.keys(opts).forEach(function (k) {
        var v = opts[k];
        if (v === undefined || v === null || v === '') return;
        qs.push(encodeURIComponent(k) + '=' + encodeURIComponent(v));
      });
      return moduleGet('/m/qbank/list', qs, '题库载入失败');
    },

    qbankDetail: function (qid) {
      return moduleGet('/m/qbank/detail', ['qid=' + encodeURIComponent(qid)], '题目载入失败');
    },

    /* 报错回流（ADR-022）：做题时一键把"这题有问题"入队。
       POST /m/feedback/file —— 入参 qid + kind（stem/answer/ocr/other）+ 可选 note。
       模块路由的 POST 也走同一个 `request` 出口（唯一 HTTP 出口这条纪律不破）。 */
    feedbackFile: function (opts) {
      opts = opts || {};
      return request('POST', '/m/feedback/file', opts).then(function (r) {
        if (r.status === 200 && r.data) return r.data;
        var err = new Error((r.data && (r.data.message || r.data.error)) || ('报错失败 HTTP ' + r.status));
        err.code = r.data && r.data.error;
        err.status = r.status;
        throw err;
      });
    },

    /* 同步状态订阅（给 index.html 的状态灯用） */
    onChange: function (fn) { listeners.push(fn); try { fn(status()); } catch (e) { /* 忽略 */ } },
    status: status
  };

  /* 模块路由的 GET（查询串即入参；服务端把 query 合并进 payload）。
     统一在这里把非 200 变成带 code 的 Error —— 调用方的 catch 只认这一种形状。 */
  function moduleGet(path, qs, failMsg) {
    return request('GET', path + (qs && qs.length ? '?' + qs.join('&') : '')).then(function (r) {
      if (r.status === 200 && r.data) return r.data;
      var err = new Error((r.data && (r.data.message || r.data.error)) || (failMsg + ' HTTP ' + r.status));
      err.code = r.data && r.data.error;
      err.status = r.status;
      throw err;
    });
  }

  root.MDStore = MDStore;
})(typeof window !== 'undefined' ? window : this);
