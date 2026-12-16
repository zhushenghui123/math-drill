/**
 * 题号深链（`/?qid=...&action=...`）的**纯解析层**。
 *
 * ## 为什么要有这个文件
 *
 * 用户在研数（`math-drill`）看题/复盘时，希望点一个「请教练讲这题」就能
 * 跳到本 Agent 并**带着这道题的上下文**开始。这是两个系统之间唯一需要的
 * 耦合：一个 URL。
 *
 * ## 一条绝对红线：GET 参数**绝不自动发送**
 *
 * 解析结果只用来**新建会话 + 预填输入框**，绝不自动 `POST /runs`。
 * 理由不是洁癖：
 *
 *   · 本进程每次调用都在花用户的 API 额度；
 *   · 一个跨站链接（`<img src="http://127.0.0.1:8770/?qid=x">`、
 *     邮件里的超链接、论坛里的贴图）就能让 GET 触发一次模型调用 ——
 *     这是一个**计费型 CSRF**；
 *   · 而且它还会往用户库里写一条会话，用户完全不知道发生过。
 *
 * 所以：解析 → 预填 → 等人按 Enter。人是最后一步的那个开关。
 *
 * ## 为什么非法 `qid` 是"静默忽略"而不是报错
 *
 * 脏参数唯一可能的来源是别人构造的链接。给它一条报错横幅，等于把一个
 * 陌生人可控的字符串展示在用户界面上（还可能是钓鱼话术的一部分）。
 * 直接当"没带深链"处理最干净 —— 也绝不会把它拼进提示词。
 */

/** 深链意图（解析成功的产物）。 */
export interface DeepLinkIntent {
  /** 题号（已通过白名单校验）。 */
  qid: string;
  /** 动作（未知值回退成 `explain`）。 */
  action: DeepLinkAction;
  /** 新会话的标题。 */
  sessionTitle: string;
  /** 预填到输入框里的那句话（**不自动发送**）。 */
  prefill: string;
}

export type DeepLinkAction = 'explain' | 'review' | 'hint';

/**
 * 题号白名单：字母数字 + `.` `_` `:` `-`，长度 1..64。
 *
 * ⚠️ 不含逗号/分号/空白 —— 后端的 `math_drill_stem` 只接受**一个**题号
 * （传一串会被 400 拒掉），而 `"s1,s2"` 这类值还会让模型以为可以一次问两题。
 * 不含 `<` `>` / 引号 / 控制字符：这个值会进提示词，也（通过标题）进 DOM。
 */
export const COACH_QID_RE = /^[A-Za-z0-9._:-]{1,64}$/;

interface Template {
  readonly title: (qid: string) => string;
  readonly prompt: (qid: string) => string;
}

const TEMPLATES: Readonly<Record<DeepLinkAction, Template>> = {
  explain: {
    title: (qid) => `题 ${qid} · 讲题`,
    prompt: (qid) =>
      `请帮我讲一下题目 ${qid}：先用 math_drill_stem 查看题面，按引导式一步步带我分析思路，不要直接给出最终答案。`,
  },
  review: {
    title: (qid) => `题 ${qid} · 复盘`,
    prompt: (qid) =>
      `请帮我复盘题目 ${qid}：先用工具查询这道题的题面与我的历史作答记录，帮我总结卡点和易错处。`,
  },
  hint: {
    title: (qid) => `题 ${qid} · 提示`,
    prompt: (qid) =>
      `我在做题目 ${qid} 时卡住了，请先用 math_drill_stem 查看题面，只给我第一步的切入提示，不要剧透后续步骤。`,
  },
};

/**
 * 解析 `location.search`（含前导 `?`，或空串）。
 *
 * 返回 `null` = "没有可用的深链"（没带 `qid` / `qid` 非法）。
 * `action` 缺失或未知值一律回退 `explain` —— 一个拼错的 `action`
 * 不该让整个链接失效。
 */
export function parseDeepLink(search: string): DeepLinkIntent | null {
  let params: URLSearchParams;
  try {
    params = new URLSearchParams(search);
  } catch {
    return null;
  }

  // ⚠️ **不 trim**：`" s1"` 这种带空白的值必须原样判为非法（见文件头红线段）。
  //    trim 会让它变成一个"看起来合法的题号"，而链接里多出来的空白恰恰是
  //    粘贴出错/注入尝试的形态。
  const qid = params.get('qid') ?? '';
  if (!COACH_QID_RE.test(qid)) return null;

  const rawAction = (params.get('action') ?? '').trim().toLowerCase();
  const action: DeepLinkAction =
    rawAction === 'review' || rawAction === 'hint' ? rawAction : 'explain';

  const tpl = TEMPLATES[action];
  return {
    qid,
    action,
    sessionTitle: tpl.title(qid),
    prefill: tpl.prompt(qid),
  };
}

/**
 * 清掉 URL 里的 query，但**保留 path 与 hash**。
 *
 * 为什么必须清：用户刷新页面时不该再建一个新会话（同一个链接刷三次 =
 * 三个空会话）。`replaceState` 而不是 `pushState`：不要在浏览器历史里
 * 留一条"刚被清掉 query 的页面"让后退变得莫名其妙。
 */
export function stripSearchFromUrl(loc: {
  pathname: string;
  hash: string;
}): string {
  return `${loc.pathname}${loc.hash}`;
}
