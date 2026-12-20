/**
 * transport.ts —— 教练（agent v2）与后端之间的**唯一 HTTP 出口**。
 *
 * 这个文件是 `Agent project/v2/web/src/{api.ts,sse.ts}` 的**合并 + 加固**版本，
 * 随前端迁入研数控制台（`math-drill/frontend`）。两边的业务语义没变：会话 CRUD、
 * 提交、取消、审批决断、模型元信息，以及 SSE 事件流。
 *
 * ## 与原来那份的两个真实差异（不是美容）
 *
 * ### ① 路径前缀：`/coach-api/*`，不是 `/api/*`
 *
 * 现在是**同一个域名**下两个进程：研数自己的 bridge 占 `/api/*`，教练后端仍是
 * `/api/*`（它的 12 条路由一字未改）。所以反代要把 `/coach-api/xxx` 改写成
 * `/api/xxx` 再交给教练进程。前端只认 `COACH_API_PREFIX` 这一个常量 ——
 * 改前缀只改这一行，不会散落到 20 个调用点里。
 *
 * ### ② 三种"其实没到后端"的响应必须被认出来
 *
 * | 形态 | 真相 |
 * |---|---|
 * | `opaqueredirect` / 3xx | 反代的登录网关（Authelia）在 302 |
 * | 401 / 403 | 教练进程自己的身份闸（`--require-proxy-user`）不让过 |
 * | 200 + `text/html` | 跟随了重定向，拿到的是**登录页 HTML** |
 *
 * 第三种最阴：`res.ok === true`，老代码会拿 `res.text()` 去 `JSON.parse`，
 * 于是报出一个与真实原因毫无关系的「Unexpected token <」。
 * 所以这里**显式** `redirect: 'manual'`，并把三种形态统一成 `CoachAuthError`。
 *
 * ## 为什么所有错误都归一成 `ApiError` / `CoachAuthError`
 *
 * 后端有两种错误形状：
 *   · `{detail: string}`                 —— 普通 HTTPException
 *   · `{detail: string, active_run_id}`  —— 409（平铺的 `ConflictBody`）
 * 调用方不该每次都 `if (res.status === 409) ...` 再去看 body 长什么样。
 */

import type {
  AgentEvent,
  Attempt,
  ConflictBody,
  EventType,
  Message,
  RunCreated,
  Session,
  SessionDetail,
} from './types';
import { isEventType } from './types';

/**
 * 教练后端的同源前缀。**唯一来源** —— 所有请求都从 `request()` / SSE 的 URL
 * 拼它，业务代码里不许再出现字面量 `/api/`。
 *
 * 生产：Caddy `handle_path /coach-api/*` → `reverse_proxy 127.0.0.1:8770` 并改写回 `/api/*`；
 * 开发：`vite.config.ts` 的 `server.proxy['/coach-api']` 做同样的事。
 */
export const COACH_API_PREFIX = '/coach-api';

/** 「其实没到后端」的四类失败（`not-found` 只在 SSE 那条路上出现，见 `gateFailureOf`）。 */
export type CoachAuthFailureKind = 'redirect' | 'unauthorized' | 'forbidden' | 'login-page';

/** 鉴权/反代层拦下的结构化错误。**不是** `ApiError`：请求根本没到教练后端。 */
export class CoachAuthError extends Error {
  readonly kind: CoachAuthFailureKind;
  /** HTTP 状态。`opaqueredirect` 拿不到真实状态码，此时是 `0`。 */
  readonly status: number;

  constructor(kind: CoachAuthFailureKind, status: number, message?: string) {
    super(message ?? DEFAULT_AUTH_MESSAGES[kind]);
    this.name = 'CoachAuthError';
    this.kind = kind;
    this.status = status;
  }
}

const DEFAULT_AUTH_MESSAGES: Record<CoachAuthFailureKind, string> = {
  redirect: '前置反代把请求重定向了（登录态失效？）',
  unauthorized: '未通过身份校验（需要访问口令）',
  forbidden: '当前用户无权使用教练',
  'login-page': '拿到了 HTML 登录页，不是 JSON 响应',
};

function isRedirect(res: Response): boolean {
  // 浏览器：`opaqueredirect`；Node/undici（单测环境）：3xx 原样返回
  return res.type === 'opaqueredirect' || (res.status >= 300 && res.status < 400);
}

function isHtml(res: Response): boolean {
  return (res.headers.get('content-type') ?? '').toLowerCase().includes('text/html');
}

/** 从已解析的 body / 原文里取 `detail`（取不到就用兜底文案）。 */
function detailOf(parsed: unknown, text: string, fallback: string): string {
  if (parsed !== null && typeof parsed === 'object' && 'detail' in parsed) {
    return String((parsed as { detail: unknown }).detail);
  }
  return text.trim() || fallback;
}

/**
 * SSE 连接的"不该重连"判据。
 *
 * 返回 `null` = 这条响应可以当流读（或是一次可重试的普通失败）；
 * 返回字符串 = **立刻停流、0 次重试**，并把这个类别交给 `onAuthExpired`。
 *
 * ⚠️ `404` 归到 `onError` 而不是 `onAuthExpired`：它通常意味着 run id 不存在
 * （或这条路由被挂错了），重试同样无用，但用户该看到的是"没有这条流"。
 */
export type SseFatalKind = CoachAuthFailureKind | 'not-found' | 'not-sse';

/**
 * 200 但**不是** `text/event-stream` 也算终态失败。
 *
 * 三种真实来源：
 *   · 反代把请求打到了 SPA 静态托管（`index.html`）—— 路由挂错了；
 *   · 后端某个中间件回了一份 JSON 错误体（200 + `application/json`）；
 *   · 401/403 被某个网关改写成 200 + 文本。
 *
 * ⚠️ 这三种都**不能重试**：退避重连只会把同一份 HTML/JSON 再抓 6 次，
 *    而界面上显示的是「重连中…」转圈十秒 —— 与真实原因（这条路根本没有流）对不上。
 */
function gateFailureOf(res: Response): SseFatalKind | null {
  if (isRedirect(res)) return 'redirect';
  if (res.status === 401) return 'unauthorized';
  if (res.status === 403) return 'forbidden';
  if (res.status === 404) return 'not-found';
  if (res.ok) {
    const ct = (res.headers.get('content-type') ?? '').toLowerCase();
    if (ct.includes('text/event-stream')) return null;
    // HTML 登录页走鉴权语义；其余（application/json、text/plain…）是"路由/响应类型不对"
    return isHtml(res) ? 'login-page' : 'not-sse';
  }
  return null;
}

export class ApiError extends Error {
  readonly status: number;
  /** 仅 409 时有值。 */
  readonly conflict: ConflictBody | null;
  /** 原始响应体（排障用，不要把整个对象打到用户界面）。 */
  readonly body: unknown;

  constructor(status: number, message: string, body: unknown, conflict: ConflictBody | null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
    this.conflict = conflict;
  }
}

/** 网络层失败（没拿到响应）——和"服务端返回了错误"是两件事。 */
export class NetworkError extends Error {
  /** `Error.cause` 是 ES2022 的内置字段，这里显式声明为 override。 */
  override readonly cause: unknown;
  constructor(message: string, cause: unknown) {
    super(message);
    this.name = 'NetworkError';
    this.cause = cause;
  }
}

interface RequestOptions {
  method?: string;
  body?: unknown;
  signal?: AbortSignal;
}

async function request<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const { method = 'GET', body, signal } = opts;

  const url = COACH_API_PREFIX + path;
  let res: Response;
  try {
    res = await fetch(url, {
      method,
      signal,
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: 'same-origin',
      redirect: 'manual',
      // ⚠️ 三个都必须写死：
      //   · `credentials: 'same-origin'` —— 研数控制台的 Authelia 会话 cookie 要自动带上
      //     （不带就直接被反代 302 到登录页，症状是"所有接口都失败"）；
      //   · `redirect: 'manual'` —— 必须是 manual。跟随重定向的话，
      //     Authelia 的 302 会被浏览器透明地变成一份 **200 的 HTML 登录页**，
      //     而 `res.ok === true`，调用方会把登录页当数据解析（表现为
      //     "JSON 解析失败"这种与真实原因毫无关系的报错）；
      //   · 路径走 `/coach-api` 前缀 —— 同源同时还有研数自己的 `/api/*`，
      //     两者**不能**撞（见 COACH_API_PREFIX 注释）。
    });
  } catch (e) {
    // 主动 abort 不要包成 NetworkError —— 调用方需要区分
    // "用户切走了" 和 "网络断了"。浏览器 abort 会抛 DOMException。
    if (e instanceof DOMException && e.name === 'AbortError') throw e;
    throw new NetworkError(`请求失败：${method} ${path}`, e);
  }

  if (res.status === 204) return undefined as T;

  // ⚠️ 重定向要**在读 body 之前**判：`opaqueredirect` 的 body 是 null、status 是 0。
  if (isRedirect(res)) {
    throw new CoachAuthError('redirect', res.status, '前置反代把请求重定向了（登录态失效？）');
  }

  // 先读文本再尝试 parse —— 服务端 500 时返回的是纯文本 "Internal Server Error"，
  // 直接 res.json() 会抛一个和真实问题完全无关的 JSON 解析错误。
  const text = await res.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = text;
    }
  }

  // 401/403 与「200 的 HTML 登录页」是**同一类**事实：请求根本没到教练后端。
  // 它们不该退化成 `ApiError`（那是"后端回答了，但回答是错的"）。
  if (res.status === 401) {
    throw new CoachAuthError('unauthorized', 401, detailOf(parsed, text, '需要访问口令'));
  }
  if (res.status === 403) {
    throw new CoachAuthError('forbidden', 403, detailOf(parsed, text, '代理身份不符'));
  }
  if (res.ok && isHtml(res)) {
    throw new CoachAuthError('login-page', res.status, '拿到了 HTML 登录页，不是 JSON');
  }

  if (!res.ok) {
    const conflict =
      res.status === 409 && parsed !== null && typeof parsed === 'object' && 'active_run_id' in parsed
        ? (parsed as ConflictBody)
        : null;
    const message =
      res.status === 409 && conflict
        ? conflict.detail
        : parsed !== null && typeof parsed === 'object' && 'detail' in parsed
          ? String((parsed as { detail: unknown }).detail)
          : text || `HTTP ${res.status}`;
    throw new ApiError(res.status, message, parsed, conflict);
  }

  return parsed as T;
}

// ============================================================
// 鉴权（仅在服务端配了访问口令时才有意义）
// ============================================================

/** `GET /api/auth/status` 的响应体。 */
export interface AuthStatus {
  /** 服务端要不要口令。`false` = 本机零配置模式，前端零变化。 */
  auth_required: boolean;
  /**
   * 当前这次请求在教练后端眼里算不算已认证。
   *
   * ⚠️ 反代身份模式下（`proxy_user_required === true`）它可能是 `false` ——
   *    那意味着**这次请求的 `Remote-User` 不是要求的那个人**（或压根没有这个头）。
   *    此时界面必须显示"无权使用"而**不是**口令登录框：口令模式没开，
   *    输什么都没用。判据见 `CoachProvider` 的 gate 状态机。
   */
  authenticated: boolean;
  /**
   * 反代身份闸是否开着（`--require-proxy-user` / `V2_REQUIRE_PROXY_USER`）。
   *
   * 只需要"有没有"这一个布尔：要求的**用户名**不该被前端知道（后端也不回显）。
   */
  proxy_user_required?: boolean;
}

export function getAuthStatus(signal?: AbortSignal): Promise<AuthStatus> {
  return request<AuthStatus>('/auth/status', { signal });
}

/**
 * 口令换 Cookie。
 *
 * ⚠️ 服务端回的是 `Set-Cookie: v2_session=<HMAC 摘要>; HttpOnly; SameSite=Lax`。
 *    前端**拿不到也读不了**那个值（HttpOnly），也不需要 —— 之后的请求
 *    由浏览器自动带上。这正是"不把口令放进 localStorage"的做法。
 */
export function login(token: string, signal?: AbortSignal): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>('/auth/login', {
    method: 'POST',
    body: { token },
    signal,
  });
}

export function logout(signal?: AbortSignal): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>('/auth/logout', { method: 'POST', signal });
}

// ============================================================
// 会话
// ============================================================

export function listSessions(signal?: AbortSignal): Promise<Session[]> {
  return request<Session[]>('/sessions', { signal });
}

export function createSession(title: string, signal?: AbortSignal): Promise<Session> {
  return request<Session>('/sessions', {
    method: 'POST',
    body: { title },
    signal,
  });
}

export function getSession(sid: string, signal?: AbortSignal): Promise<SessionDetail> {
  return request<SessionDetail>(`/sessions/${encodeURIComponent(sid)}`, { signal });
}

export function patchSession(
  sid: string,
  title: string,
  signal?: AbortSignal,
): Promise<Session> {
  return request<Session>(`/sessions/${encodeURIComponent(sid)}`, {
    method: 'PATCH',
    body: { title },
    signal,
  });
}

export function deleteSession(sid: string, signal?: AbortSignal): Promise<void> {
  return request<void>(`/sessions/${encodeURIComponent(sid)}`, {
    method: 'DELETE',
    signal,
  });
}

// ============================================================
// 消息 / 痕迹
// ============================================================

export function listMessages(
  sid: string,
  afterSeq = 0,
  signal?: AbortSignal,
): Promise<Message[]> {
  const q = afterSeq > 0 ? `?after_seq=${afterSeq}` : '';
  return request<Message[]>(`/sessions/${encodeURIComponent(sid)}/messages${q}`, {
    signal,
  });
}

export function listAttempts(sid: string, signal?: AbortSignal): Promise<Attempt[]> {
  return request<Attempt[]>(`/sessions/${encodeURIComponent(sid)}/attempts`, {
    signal,
  });
}

// ============================================================
// 提交 / 取消
// ============================================================

export function submitRun(
  sid: string,
  text: string,
  signal?: AbortSignal,
): Promise<RunCreated> {
  return request<RunCreated>(`/sessions/${encodeURIComponent(sid)}/runs`, {
    method: 'POST',
    body: { text },
    signal,
  });
}

/**
 * 协作式取消。
 *
 * ⚠️ `signalled: false` **不是错误** —— 它表示这条 Run 已经不在活跃状态
 * （可能刚好自然结束了）。那是一次正常的竞态，不要报错给用户。
 */
export function cancelRun(
  rid: string,
  signal?: AbortSignal,
): Promise<{ run_id: string; signalled: boolean }> {
  return request<{ run_id: string; signalled: boolean }>(
    `/runs/${encodeURIComponent(rid)}/cancel`,
    { method: 'POST', signal },
  );
}

// ============================================================
// 审批决断
// ============================================================

/** `POST /api/runs/{rid}/approvals/{aid}` 的 202 响应体。 */
export interface ApprovalDecisionResult {
  approval_id: string;
  outcome: string;
}

/**
 * 兑现一次审批（`allow` = 本次批准，`deny` = 拒绝）。
 *
 * ⚠️ **202 只表示"决断已记录"**，不代表工具已经跑完 —— 工具的执行结果
 *    走 SSE（`approval_resolved` → `tool_finished` → `message_committed`）。
 *    所以 202 之后**不要**乐观地把卡片改成终态，等 SSE 把那一条推回来。
 *
 * 409 有三种（`ApiError.conflict.code`）：`already_resolved` /
 * `approval_voided` / `run_not_waiting`；404 = 审批不存在（或不属于这个 rid）。
 */
export function decideApproval(
  rid: string,
  aid: string,
  decision: 'allow' | 'deny',
  signal?: AbortSignal,
): Promise<ApprovalDecisionResult> {
  return request<ApprovalDecisionResult>(
    `/runs/${encodeURIComponent(rid)}/approvals/${encodeURIComponent(aid)}`,
    { method: 'POST', body: { decision }, signal },
  );
}

// ============================================================
// 模型元信息
// ============================================================

/**
 * `GET /api/meta` —— 状态栏要用的静态信息。
 *
 * ## `context_window` 为 `null` 是**有意义的**
 *
 * 不是 0，是"不知道"。此时 ContextMeter 整块不渲染 ——
 * 画一个假百分比比不画坏得多。
 */
export interface MetaResponse {
  model: string;
  context_window: number | null;
  /** `models`（上游自报）/ `env`（人工配置）/ `unknown`（都不知道） */
  context_source: string;
  /** 系统提示词的**字符数**（不是 token 数，语言相关的折算在前端做） */
  system_prompt_chars: number;
  /** 工具 schema JSON 的字符数 */
  tool_schema_chars: number;
}

export function getMeta(signal?: AbortSignal): Promise<MetaResponse> {
  return request<MetaResponse>('/meta', { signal });
}

// ============================================================
// 每用户的上游模型凭据（BYOK，ADR-065 / ADR-069）
// ============================================================

/**
 * `GET /api/settings/llm` 的响应体（**脱敏**：没有 `api_key`，只有末 4 位 `key_hint`）。
 *
 * `providers` 是服务端 `coach.llm_keys.PROVIDERS` 那张表的 id 列表 —— **单一来源**，
 * 前端下拉框照它渲染。别在前端再抄一份枚举：服务端加了第七家时页面会静默少一项。
 */
export interface LlmSettingsView {
  configured: boolean;
  /** 选中的服务端 provider id（空 / `null` = 沿用实例默认上游）。 */
  provider: string | null;
  /** 服务端查表得到的端点（只是给用户看"你连到哪"，**不是**用户输入）。 */
  provider_url: string | null;
  model: string | null;
  /** 末 4 位，形如 `…cdef`。**永远不是** key 全文。 */
  key_hint: string | null;
  providers: string[];
  /** 没配自己的 key 时，管理员回落到实例那份 —— 有它就能直接用。 */
  fallback_available: boolean;
}

export interface LlmSettingsInput {
  /** 留空 = 沿用实例默认上游。 */
  provider?: string;
  model?: string;
  api_key: string;
}

export function getLlmSettings(signal?: AbortSignal): Promise<LlmSettingsView> {
  return request<LlmSettingsView>('/settings/llm', { signal });
}

export function putLlmSettings(
  body: LlmSettingsInput,
  signal?: AbortSignal,
): Promise<LlmSettingsView> {
  return request<LlmSettingsView>('/settings/llm', { method: 'PUT', body, signal });
}

export function deleteLlmSettings(signal?: AbortSignal): Promise<LlmSettingsView> {
  return request<LlmSettingsView>('/settings/llm', { method: 'DELETE', signal });
}

export type SseState = 'idle' | 'connecting' | 'streaming' | 'reconnecting' | 'error';

export interface SseHandlers {
  /** 一条业务事件。**心跳不会走到这里。** */
  onEvent: (ev: AgentEvent) => void;
  /** 状态变化。 */
  onStateChange?: (state: SseState) => void;
  /**
   * 收到「你被踢了」提示（服务端慢订阅者淘汰）。
   *
   * 这是**唯一**能区分"Run 结束了"和"我被踢了但 Run 还在跑"的信号。
   */
  onDropped?: (detail: string) => void;
  /** 需要人工介入（连续重连失败）。 */
  onError?: (err: Error) => void;
  /**
   * 这条流**根本不该重连**：被鉴权/反代层拦下（401/403/重定向/HTML 登录页）。
   *
   * ⚠️ 与 `onError` 分开是判据：`onError` 是"网络/服务端失败，值得重试"，
   * 这个回调是"身份或路由不对，重试永远无用" —— 消费方要做的动作不同
   * （前者提示重连，后者把界面切到"重新登录/无权限"）。
   */
  onAuthExpired?: (kind: CoachAuthFailureKind) => void;
  /**
   * 终态失败但**不是鉴权**（404 端点不存在 / 200 但不是事件流）。
   *
   * 与 `onError` 分开：`onError` 现在只用于"重连次数用尽"，
   * 那时 Run **可能仍在跑**，不能清 `activeRunId`；而这里必须清。
   */
  onFatalError?: (err: Error) => void;
  /**
   * 确认这个 Run 已经不在服务端活跃了（`checkActive` 返回的不是本 Run）。
   *
   * ⚠️ 这个回调**必须存在**：否则流的消费方（runtime）永远不知道
   *    "Run 结束了" —— `activeRunId` 卡住不清、draft 残留在屏幕上、
   *    断线期间落库的最终消息也不会被回拉。表现是按钮永久停在
   *    "停止生成"，草稿光标永久定格。
   *
   *    不能靠 `onStateChange('idle')` 代替：`idle` 也可能是正常结束，
   *    语义不同。
   */
  onRunGone?: () => void;
}

export interface SseOptions {
  /** Run id。 */
  runId: string;
  /** 从哪个 seq 之后开始。`0` = 从头。 */
  after: number;
  /**
   * 当前会话还有没有活跃 Run。
   *
   * 用于「重连后 0 事件立刻 EOF」的防死循环判断：
   * 如果这里返回的 `activeRunId` 已经不是我们订阅的那个，
   * 说明 Run 早就结束了，该收尾而不是继续重连。
   *
   * 不传则退化为"最多重试 N 次"。
   */
  checkActive?: () => Promise<string | null>;
  /** 重连退避：首次延迟（ms）。 */
  baseDelayMs?: number;
  /** 重连退避：上限（ms）。 */
  maxDelayMs?: number;
  /** 连续失败多少次后转 `error`。 */
  maxConsecutiveFailures?: number;
}

const DEFAULTS = {
  baseDelayMs: 300,
  maxDelayMs: 5_000,
  maxConsecutiveFailures: 6,
} as const;

/** 一条 SSE 帧的解析中间态。 */
interface FrameAccumulator {
  /** `event:` 行（可选）。 */
  event: string | null;
  /** `data:` 行的拼接（SSE 允许一个事件有多条 data）。 */
  data: string[];
}

/**
 * 一个可手动推进的 SSE 解析器。
 *
 * 抽成类而不是内联在流循环里，是为了**能单独测** ——
 * 包括最讨厌的 UTF-8 分包和跨 chunk 的帧边界。
 */
export class SseParser {
  private buf = '';
  /** ⚠️ 必须用流式 decode，否则 3 字节中文字符被 chunk 切开会出乱码。 */
  private readonly decoder = new TextDecoder('utf-8');

  /** 喂一段原始字节，返回这次能解析出的完整帧。 */
  push(chunk: Uint8Array): ParsedFrame[] {
    this.buf += this.decoder.decode(chunk, { stream: true });
    return this.drain();
  }

  /** 流结束时把残留刷出来（不完整的帧丢弃）。 */
  flush(): ParsedFrame[] {
    this.buf += this.decoder.decode();
    const out = this.drain();
    // 残留没有以空行结尾 —— 不是一个完整的帧，丢弃
    this.buf = '';
    return out;
  }

  private drain(): ParsedFrame[] {
    const frames: ParsedFrame[] = [];
    // SSE 帧分隔符是空行。兼容 \r\n 和 \n。
    let idx: number;
    while ((idx = this.buf.search(/\r?\n\r?\n/)) !== -1) {
      const raw = this.buf.slice(0, idx);
      const sep = this.buf.slice(idx).match(/^\r?\n\r?\n/)?.[0] ?? '\n\n';
      this.buf = this.buf.slice(idx + sep.length);
      const frame = parseFrame(raw);
      if (frame !== null) frames.push(frame);
    }
    return frames;
  }
}

export interface ParsedFrame {
  /** 注释帧（心跳）——`true` 时其他字段无意义。 */
  comment: boolean;
  /** 注释内容（心跳是 `keep-alive`）。 */
  commentText: string;
  /** `id:` 行的数字。瞬态事件没有这一行。 */
  id: number | null;
  event: string | null;
  data: string | null;
}

function parseFrame(raw: string): ParsedFrame | null {
  if (raw.trim() === '') return null;

  const lines = raw.split(/\r?\n/);
  const acc: FrameAccumulator = { event: null, data: [] };
  let id: number | null = null;
  let comment = false;
  let commentText = '';

  for (const line of lines) {
    if (line === '') continue;
    // 注释帧：冒号开头。心跳就是 `: keep-alive`
    if (line.startsWith(':')) {
      comment = true;
      commentText = line.slice(1).trim();
      continue;
    }
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    // 规范：冒号后可以有一个空格，要去掉
    let value = colon === -1 ? '' : line.slice(colon + 1);
    if (value.startsWith(' ')) value = value.slice(1);

    switch (field) {
      case 'id':
        // ⚠️ 瞬态事件（seq=0）后端**不发** id 行；能收到 id 就一定是持久事件
        if (/^\d+$/.test(value)) id = Number(value);
        break;
      case 'event':
        acc.event = value;
        break;
      case 'data':
        acc.data.push(value);
        break;
      default:
        break;
    }
  }

  if (comment && acc.data.length === 0) {
    return { comment: true, commentText, id: null, event: null, data: null };
  }

  return {
    comment: false,
    commentText: '',
    id,
    event: acc.event,
    data: acc.data.length > 0 ? acc.data.join('\n') : null,
  };
}

/** 把一帧转成业务事件。解析失败返回 `null`（跳过，不炸整条流）。 */
export function frameToEvent(frame: ParsedFrame): AgentEvent | null {
  if (frame.comment || frame.data === null) return null;

  let obj: unknown;
  try {
    obj = JSON.parse(frame.data);
  } catch {
    return null;
  }
  if (obj === null || typeof obj !== 'object') return null;

  const rec = obj as { type?: unknown; seq?: unknown; data?: unknown };
  if (typeof rec.type !== 'string' || !isEventType(rec.type)) return null;

  // 后端把 {type, seq, data} 整个塞进 data: 行
  const seq = typeof rec.seq === 'number' ? rec.seq : (frame.id ?? 0);
  const data = rec.data !== null && typeof rec.data === 'object' ? rec.data : {};

  return { type: rec.type as EventType, seq, data } as AgentEvent;
}

/**
 * 开一条 SSE 连接，自动重连直到收到 `run_finished` 或主动 `stop()`。
 *
 * 返回一个句柄，调用方负责 `stop()`（组件卸载、切换会话时）。
 */
export interface SseHandle {
  stop: () => void;
  /** 当前已确认收到的最大持久 seq。 */
  lastSeq: () => number;
  state: () => SseState;
}

export function subscribeRunEvents(opts: SseOptions, handlers: SseHandlers): SseHandle {
  const baseDelay = opts.baseDelayMs ?? DEFAULTS.baseDelayMs;
  const maxDelay = opts.maxDelayMs ?? DEFAULTS.maxDelayMs;
  const maxFailures = opts.maxConsecutiveFailures ?? DEFAULTS.maxConsecutiveFailures;

  let state: SseState = 'idle';
  let lastSeq = opts.after;
  let stopped = false;
  let failures = 0;
  let ctrl: AbortController | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const setState = (s: SseState) => {
    if (state === s) return;
    state = s;
    handlers.onStateChange?.(s);
  };

  const stop = () => {
    stopped = true;
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
    ctrl?.abort();
    ctrl = null;
    setState('idle');
  };

  const scheduleReconnect = async () => {
    if (stopped) return;

    // ⚠️ 防死循环：如果上一次连接 0 事件就 EOF，先问后端"这个 Run 还活着吗"。
    //
    // 场景：Run 早已结束，客户端带着 `after=lastSeq` 重连 ——
    // 服务端看到 after 越过末尾，立刻关流，什么都不发。
    // 这时候无脑重连会变成一个忙等死循环。
    if (failures > 0 && opts.checkActive) {
      try {
        const activeId = await opts.checkActive();
        if (activeId !== opts.runId) {
          // Run 不在了 —— 收尾，并**明确通知消费方**（见 onRunGone 注释）
          stopped = true;
          setState('idle');
          handlers.onRunGone?.();
          return;
        }
      } catch {
        // 查询失败就当"还不知道"，继续退避重连
      }
    }

    if (failures >= maxFailures) {
      setState('error');
      handlers.onError?.(new Error(`SSE 连续重连失败 ${failures} 次，已停止`));
      return;
    }

    failures += 1;
    // 指数退避，带上限
    const delay = Math.min(baseDelay * 2 ** (failures - 1), maxDelay);
    setState('reconnecting');
    timer = setTimeout(() => {
      timer = null;
      void connect();
    }, delay);
  };

  const connect = async (): Promise<void> => {
    if (stopped) return;
    setState(failures > 0 ? 'reconnecting' : 'connecting');

    ctrl = new AbortController();
    const parser = new SseParser();
    let sawFinished = false;
    let eventCount = 0;

    try {
      const res = await fetch(
        `${COACH_API_PREFIX}/runs/${encodeURIComponent(opts.runId)}/events?after=${lastSeq}`,
        {
          signal: ctrl.signal,
          headers: { Accept: 'text/event-stream' },
          credentials: 'same-origin',
          // 同 JSON 请求：不跟随重定向（跟了就把登录页当"流"读，永远等不到 run_finished）
          redirect: 'manual',
        },
      );

      // ⚠️ **0 次重试**的失败面。这些状态码说明"这条路走不通"，指数退避重连只会
      //    把登录页再抓 6 次，界面上表现为「重连中…」转圈 10 秒然后报个网络错误 ——
      //    与真实原因（登录态没了 / 不是本人）完全对不上。
      const gate = gateFailureOf(res);
      if (gate !== null) {
        stopped = true;
        setState('error');
        if (gate === 'not-found' || gate === 'not-sse') {
          // 终态但**不是**鉴权问题：路由不存在 / 端上来的不是事件流。
          // ⚠️ 给 `onFatalError`（若有）而不是 `onError`：消费方要做的收尾
          //    比"提示一句网络错误"重 —— 必须清掉 activeRunId / draft /
          //    待决审批，否则界面永久卡在"停止生成"。
          const err =
            gate === 'not-found'
              ? new Error('SSE 端点不存在：HTTP 404')
              : new Error(
                  `SSE 端点返回的不是事件流（content-type: ${
                    res.headers.get('content-type') ?? '空'
                  }）`,
                );
          if (handlers.onFatalError) handlers.onFatalError(err);
          else handlers.onError?.(err);
        } else if (handlers.onAuthExpired) {
          handlers.onAuthExpired(gate);
        } else {
          // 没有接 auth 回调的调用方（例如只取了纯逻辑核的页面）也不能静默死掉
          handlers.onError?.(new CoachAuthError(gate, res.status, 'SSE 被鉴权/路由层拦下'));
        }
        return;
      }

      if (!res.ok || res.body === null) {
        throw new Error(`SSE 连接失败：HTTP ${res.status}`);
      }

      setState('streaming');
      const reader = res.body.getReader();

      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if (value === undefined) continue;

        for (const frame of parser.push(value)) {
          const ev = frameToEvent(frame);
          // 心跳帧：只用于保活，**不推进 lastSeq**
          if (ev === null) continue;

          eventCount += 1;

          // 持久事件的 seq 才能推进断点
          if (ev.seq > 0 && ev.seq > lastSeq) lastSeq = ev.seq;

          if (ev.type === 'notice') {
            const notice = ev.data as { reason?: string; detail?: string };
            if (notice.reason === 'slow_consumer_dropped') {
              handlers.onDropped?.(notice.detail ?? '客户端消费过慢，服务端已丢弃该订阅');
            }
          }

          handlers.onEvent(ev);

          if (ev.type === 'run_finished') {
            sawFinished = true;
          }
        }

        if (sawFinished) break;
      }

      // 流正常结束
      if (sawFinished) {
        failures = 0;
        setState('idle');
        return;
      }

      // ⚠️ EOF 但没收到 run_finished —— 两种可能：
      //   · 服务端看到 after 越过末尾、直接关流
      //   · 网络中间层掐断
      // 都进重连，由 scheduleReconnect 里的 checkActive 闸门判断该不该继续。
      // ⚠️ 这里**不再** `failures += 1` —— `scheduleReconnect` 里已经加过。
      //    两处都加会让 failures 双倍增长：正常的长流偶发断一次就吃掉
      //    两次配额，累计 3 次断线就永久进 error。
      //    `eventCount === 0` 的信息由 checkActive 闸门消费，不需要再计一次。
      await scheduleReconnect();
    } catch (e) {
      if (stopped) return;
      if (e instanceof DOMException && e.name === 'AbortError') return;
      await scheduleReconnect();
    }
  };

  void connect();

  return {
    stop,
    lastSeq: () => lastSeq,
    state: () => state,
  };
}
