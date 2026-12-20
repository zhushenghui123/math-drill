/**
 * client.ts —— **全前端唯一的 HTTP 出口**（ADR-034 决策 5，对应 `web/js/api.js` 的同构纪律）。
 *
 * 三条纪律：
 *   ① 只有本文件允许调用 `fetch`。其它文件（组件、页面、hook）一律 import 这里的函数。
 *      `src/__tests__/client-surface.test.ts` 会扫源码，出现第二个 `fetch(` 就红。
 *   ② `credentials: 'same-origin'` —— 会话是 `HttpOnly; Secure; SameSite=Strict` 的 cookie，
 *      不显式带上就等于没登录。
 *   ③ 失败一律抛**结构化** `ApiError`（带 `kind` / `status` / 服务端 `code`），
 *      调用方按 `kind` 分支，**不要**在组件里猜状态码含义。
 *
 * 与旧 `web/js/api.js` 的关系：`stampSections()` 的行为**逐字节兼容**（ADR-028 的现场教训——
 * 时间戳不盖，段首推之后永远不再更新，而状态灯一路报"已同步"）。改它之前先读 ADR-028。
 */

import type {
  AttemptsQuery,
  AttemptsResponse,
  BlobData,
  BlobEnvelope,
  BlobSection,
  CoachListParams,
  CoachListResponse,
  ConflictResponse,
  DailyResponse,
  FeedbackFileRequest,
  FeedbackFileResponse,
  JudgeRequest,
  JudgeResult,
  KpResponse,
  QbankDetailResponse,
  QbankListParams,
  QbankListResponse,
  QuestionResponse,
  SettingsPutRequest,
} from './types'
import { FEEDBACK_MAX_NOTE } from './types'

// ---------------------------------------------------------------- 错误

/**
 * 失败分档。**这是一份契约**：组件按 `kind` 决定文案与可恢复性，
 * 所以新增分档必须同时更新展示层，别在调用点临时判断 `status === 5xx`。
 */
export type ApiErrorKind =
  | 'network' // 根本没连上（离线 / bridge 没起 / DNS 挂了）
  | 'unauthorized' // 401 —— 未登录或缺会话 cookie
  | 'conflict' // 409 —— blob 版本冲突（带服务端最新副本）
  | 'rate_limited' // 429 —— 限速（§13.1）
  | 'db_busy' // 503 —— SQLite 写锁未释放（**可重试**）
  | 'bad_request' // 400 —— 入参/契约问题（**重试也不会好**）
  | 'not_found' // 404 —— 没有这个路由 / 题号 / rpc
  | 'server' // 5xx 其它 —— 结构性故障（**不是**可重试错误，见 ADR-030）
  | 'http' // 其它非 2xx（例如 403）

export class ApiError extends Error {
  readonly kind: ApiErrorKind
  /** HTTP 状态码；`network` 与本地预校验失败时为 `0`。 */
  readonly status: number
  /** 服务端 `body.error`（`malformed_request` / `unknown_qid` / `conflict` / `locked` …）。 */
  readonly code: string | null
  /** 原始响应体（已尽量 JSON 化），用于排障与幂等重放。 */
  readonly body: unknown
  /** 仅 `kind === 'conflict'` 时有值：服务端当前最新的 blob。 */
  readonly latest: BlobEnvelope | null

  constructor(init: {
    kind: ApiErrorKind
    status: number
    message: string
    code?: string | null
    body?: unknown
    latest?: BlobEnvelope | null
  }) {
    super(init.message)
    this.name = 'ApiError'
    this.kind = init.kind
    this.status = init.status
    this.code = init.code ?? null
    this.body = init.body ?? null
    this.latest = init.latest ?? null
  }

  /** 这个错误值得原样重试吗？（503 是"稍后重试"的契约，其它多半不是） */
  get retryable(): boolean {
    return this.kind === 'db_busy' || this.kind === 'network'
  }
}

/** 状态码 → 分档。**唯一映射点**，别在别处再写一遍 if-else。 */
function kindOfStatus(status: number): ApiErrorKind {
  if (status === 401) return 'unauthorized'
  if (status === 409) return 'conflict'
  if (status === 429) return 'rate_limited'
  if (status === 503) return 'db_busy'
  if (status === 400) return 'bad_request'
  if (status === 404) return 'not_found'
  if (status >= 500) return 'server'
  return 'http'
}

/** 给用户看的一句话（技术细节留在 `code` / `body` 里）。 */
const KIND_MESSAGE: Record<ApiErrorKind, string> = {
  network: '连不上后端（服务没起，或网络不通）',
  unauthorized: '未登录 —— 先访问 /setup?t=<token> 拿会话 cookie',
  conflict: '本地与服务端的版本冲突，正在按服务端最新版本重放',
  rate_limited: '请求太频繁（限速），稍等一下再试',
  db_busy: '服务端数据库忙（写锁未释放），稍后重试',
  bad_request: '请求不合法（参数或契约问题）',
  not_found: '服务端没有这个资源',
  server: '服务端内部错误',
  http: '请求失败',
}

// ---------------------------------------------------------------- HTTP 内核

type Method = 'GET' | 'POST' | 'PUT'

/** 解析响应体：兼容"服务端回了非 JSON"（旧 `api.js` 也是这样兜的）。 */
async function readBody(res: Response): Promise<unknown> {
  const text = await res.text()
  if (!text) return {}
  try {
    return JSON.parse(text) as unknown
  } catch {
    return { _raw: text.slice(0, 200) }
  }
}

function codeOf(body: unknown): string | null {
  if (body && typeof body === 'object' && 'error' in body) {
    const err = (body as { error?: unknown }).error
    return typeof err === 'string' ? err : null
  }
  return null
}

function messageOf(body: unknown, kind: ApiErrorKind, status: number): string {
  if (body && typeof body === 'object' && 'message' in body) {
    const msg = (body as { message?: unknown }).message
    if (typeof msg === 'string' && msg.trim()) return msg
  }
  return `${KIND_MESSAGE[kind]}（HTTP ${status}）`
}

/**
 * 唯一发请求的地方。**这个函数之外不许出现 `fetch(`**。
 *
 * @param path 以 `/` 开头的后端路径（`/api/...`、`/m/...`）。
 */
async function request<T>(method: Method, path: string, body?: unknown): Promise<T> {
  const init: RequestInit = {
    method,
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  }
  if (body !== undefined) {
    // ⚠️ 只设 Content-Type，不设 charset：服务端 `_read_json()` 按 UTF-8 解，
    //    多写一个 charset 也不会更正确，少写一个反而少一处能漂的地方。
    init.headers = { ...init.headers, 'Content-Type': 'application/json' }
    init.body = JSON.stringify(body)
  }

  let res: Response
  try {
    res = await fetch(path, init)
  } catch (cause) {
    throw new ApiError({
      kind: 'network',
      status: 0,
      message: `${KIND_MESSAGE.network}：${String((cause as Error)?.message ?? cause)}`,
    })
  }

  const parsed = await readBody(res)

  if (!res.ok) {
    const kind = kindOfStatus(res.status)
    const latest =
      kind === 'conflict' ? ((parsed as ConflictResponse | null)?.latest ?? null) : null
    throw new ApiError({
      kind,
      status: res.status,
      message: messageOf(parsed, kind, res.status),
      code: codeOf(parsed),
      body: parsed,
      latest,
    })
  }

  return parsed as T
}

// ---------------------------------------------------------------- blob 时间戳（ADR-028）

/** 一个段是不是"可盖时间戳的对象段"（非数组的对象；`null` 不算）。 */
function isStampableSection(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v)
}

/**
 * 给 blob 的**每个对象段**盖上同一个 `updated_at`。
 *
 * 与 `web/js/api.js::stampSections` **行为逐字节一致**（ADR-034 决策 5）：
 *   · 只有"非数组的对象"才算段 —— 数组与标量原样透传（`attempts` 这种数组段不盖）；
 *   · 已经是**数字**的 `updated_at` **保留**（迁移/特殊场景要能自己指定）；
 *   · 同一份 PUT 里所有段共用**同一个**时间戳 ⇒ 段间不会乱序；
 *   · **不改入参**：返回新对象、段的浅拷贝（旧实现也是浅拷贝，键序不变）。
 *
 * 为什么要盖：`contracts/blob_merge.md` 说"按 `updated_at` newer-wins"，而**谁盖**没写；
 * 服务端把缺失当 0 ⇒ 任何段首推之后永远不再更新（ADR-028 记的 26 天冻结现场）。
 */
export function stampSections(data: BlobData, now: number = Date.now()): BlobData {
  const out: BlobData = {}
  for (const key of Object.keys(data ?? {})) {
    const value = (data as Record<string, unknown>)[key]
    if (isStampableSection(value)) {
      const copy: BlobSection = { ...value }
      // 只在**缺**的时候补：调用方自带了时间戳就尊重它。
      if (typeof copy.updated_at !== 'number') copy.updated_at = now
      out[key] = copy
    } else {
      out[key] = value
    }
  }
  return out
}

/**
 * 从 blob 里剥掉**不得写回**的段。
 *
 * `attempts` 是服务端 `attempts` 表的镜像（ADR-007 已把它从 blob 退役）；
 * 把它 PUT 回去就等于开第二条写路径 —— judge 独占写入这条铁律当场破。
 * 剥除**在 `putState()` 里做**（而不是塞进 `stampSections`），
 * 因为后者要保持与旧实现逐字节兼容。
 */
export function stripNonWritableSections(data: BlobData): BlobData {
  const out: BlobData = {}
  for (const key of Object.keys(data ?? {})) {
    if (key === 'attempts') continue
    out[key] = (data as Record<string, unknown>)[key]
  }
  return out
}

// ---------------------------------------------------------------- 查询键

/**
 * TanStack Query 的键。**集中在这里**，别在组件里手写字符串数组 ——
 * 那会让 invalidation 变成"猜键名"，而猜错的症状是"改了没反应"。
 */
export const queryKeys = {
  state: () => ['state'] as const,
  daily: (exam?: string) => ['daily', exam ?? null] as const,
  /**
   * `daily` 的**前缀**键，只用于 `invalidateQueries`（ADR-071）—— 轨道进 key 之后，
   * 失效必须打掉**所有**轨道，用具体键会漏掉别的轨道那一份（同一类坑见 `attemptsAll`）。
   */
  dailyAll: () => ['daily'] as const,
  kp: () => ['kp'] as const,
  attempts: (q: AttemptsQuery = {}) => ['attempts', q.days ?? 30, q.limit ?? 200] as const,
  /**
   * `attempts` 的**前缀**键，只用于 `invalidateQueries` ——
   * 进度类的失效要打掉所有 `days/limit` 组合，用具体键会漏掉没被当前页面用到的那几个。
   * （写成 `{ queryKey: ['attempts'] }` 也能跑，但那等于在组件里手写键名，正是本对象要消灭的东西。）
   */
  attemptsAll: () => ['attempts'] as const,
  qbankList: (p: QbankListParams = {}) => ['qbank', 'list', p] as const,
  qbankDetail: (qid: string) => ['qbank', 'detail', qid] as const,
  /** 单题（含 answer/analysis）—— 浏览器会话专属（ADR-063）。 */
  question: (qid: string) => ['question', qid] as const,
  coachList: (p: CoachListParams = {}) => ['coach', 'list', p.qid ?? null] as const,
} as const

// ---------------------------------------------------------------- 查询串

/** `''`/`null`/`undefined`/空数组不写进查询串（服务端对"空串"的理解各不相同）。 */
function toQuery(params: Record<string, unknown> | undefined): string {
  if (!params) return ''
  const parts: string[] = []
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === '') continue
    if (Array.isArray(v)) {
      if (v.length === 0) continue
      parts.push(`${encodeURIComponent(k)}=${encodeURIComponent(v.join(','))}`)
      continue
    }
    parts.push(`${encodeURIComponent(k)}=${encodeURIComponent(String(v))}`)
  }
  return parts.length ? `?${parts.join('&')}` : ''
}

// ---------------------------------------------------------------- 端点

/**
 * 九个端点的强类型方法（其中 `putState` 对应 `/api/state` 的 PUT，共十次调用形态）。
 * 端点集合本身**不自造**：`/api/*` 五个是 bridge 自有端点（§11.5），
 * `/m/*` 是模块路由（加 rpc 不算加端点）。
 */
export const api = {
  // ---- /api/state
  getState(): Promise<BlobEnvelope> {
    return request<BlobEnvelope>('GET', '/api/state')
  },

  /**
   * 推一份 blob。**会先剥 `attempts`、再统一盖时间戳**。
   *
   * 冲突（409）不在这里重放：`ApiError.kind === 'conflict'` 且 `.latest` 带服务端副本，
   * 让调用方决定策略（旧 `web/js/api.js` 的选择是"采用服务端版本号后重放一次"，
   * 这一版把它留给上一层 —— 因为新前端的写面还没落地，先别假装知道策略）。
   */
  putState(data: BlobData, baseVersion: number): Promise<BlobEnvelope> {
    const payload = stampSections(stripNonWritableSections(data))
    return request<BlobEnvelope>('PUT', '/api/state', {
      base_version: baseVersion,
      data: payload,
    })
  },

  // ---- /api/daily
  /**
   * 当日题单。`exam`（可选）= 考试轨道（`math1|math2|math3`）—— 服务端按考纲收窄题池（ADR-071）。
   * **不传 = 全范围**（老调用方与 agent 行为不变）。
   */
  getDaily(exam?: string): Promise<DailyResponse> {
    const qs = exam ? `?exam=${encodeURIComponent(exam)}` : ''
    return request<DailyResponse>('GET', `/api/daily${qs}`)
  },

  // ---- /api/judge
  postJudge(payload: JudgeRequest): Promise<JudgeResult> {
    return request<JudgeResult>('POST', '/api/judge', payload)
  },

  // ---- /api/kp
  getKp(): Promise<KpResponse> {
    return request<KpResponse>('GET', '/api/kp')
  },

  // ---- /api/attempts
  getAttempts(query: AttemptsQuery = {}): Promise<AttemptsResponse> {
    const qs = toQuery({ days: query.days, limit: query.limit })
    return request<AttemptsResponse>('GET', `/api/attempts${qs}`)
  },

  // ---- /api/question（ADR-063：单题面，浏览器会话专属）
  getQuestion(qid: string): Promise<QuestionResponse> {
    return request<QuestionResponse>('GET', `/api/question${toQuery({ qid })}`)
  },

  // ---- /api/settings（ADR-063：设置段自己的版本仲裁写）
  putSettings(payload: SettingsPutRequest): Promise<BlobEnvelope> {
    return request<BlobEnvelope>('PUT', '/api/settings', payload)
  },

  // ---- /m/qbank/list
  qbankList(params: QbankListParams = {}): Promise<QbankListResponse> {
    // ⚠️ **不写死参数白名单**：全量透传（ADR-017 的教训 —— 曾经逐条 if 拼参数，
    //    服务端加了 `chapter` 而这里忘了加，点「矩阵」出来的是整个线性代数）。
    const qs = toQuery(params as Record<string, unknown>)
    return request<QbankListResponse>('GET', `/m/qbank/list${qs}`)
  },

  // ---- /m/qbank/detail
  qbankDetail(qid: string): Promise<QbankDetailResponse> {
    return request<QbankDetailResponse>(
      'GET',
      `/m/qbank/detail${toQuery({ qid })}`,
    )
  },

  // ---- /m/feedback/file
  async feedbackFile(payload: FeedbackFileRequest): Promise<FeedbackFileResponse> {
    // 本地先拦超长（服务端也会 400，但没必要让用户白等一次往返、且丢掉已输入的内容）
    if (payload.note !== undefined && payload.note.length > FEEDBACK_MAX_NOTE) {
      throw new ApiError({
        kind: 'bad_request',
        status: 0,
        message: `note 最多 ${FEEDBACK_MAX_NOTE} 字（当前 ${payload.note.length} 字）`,
        code: 'malformed_request',
      })
    }
    return request<FeedbackFileResponse>('POST', '/m/feedback/file', payload)
  },

  // ---- /m/coach/list
  coachList(params: CoachListParams = {}): Promise<CoachListResponse> {
    const qs = toQuery({ qid: params.qid })
    return request<CoachListResponse>('GET', `/m/coach/list${qs}`)
  },
} as const

export type Api = typeof api
