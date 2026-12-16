/**
 * 缓存命中率的显示。
 *
 * ## 这一份是 DSH `formatCacheHitPercent` 的**完整移植**
 *
 * 我最初只抄了"满命中返回 100"，其余部分自己写了"封顶 99.9%"。
 * 那是错的，而且错得比我以为的严重 —— 外审抓出两处：
 *
 *   1. 边界写成了 `pct > ceiling`，于是**精确中点 99.5% 进位成 100%**。
 *      这直接违背了这个函数存在的唯一理由：非满命中不能显示 100%。
 *   2. 截断成 99.9% 会让 99.97% 和 99.90% 显示成同一个数 ——
 *      前者失效率 0.03%、后者 0.10%，差 3.3 倍，而在 1M 上下文下
 *      这个差别意味着几万 token。
 *
 * 现在照抄原实现（约 40 行纯算术）。当初"太复杂不值得抄"的判断是错的：
 * 复杂度换的是**不失真**，而这个数字是用户唯一能看出缓存退化的窗口。
 *
 * ## DSH 原文（`dsh-client-ui-chat/lib/client.js` L6290-6345）
 *
 * `roundedPercentUnits` 用二分求出"不超过真实比例的最大整数百分比单位"
 * （0 位精度时 scale=100，1 位时 scale=1000）。它不是在四舍五入，
 * 而是在找**下界**，所以永远不会向上越过真实值。
 *
 * `formatCacheHitPercent` 在四舍五入会撞到 100% 时，改用动态位数：
 * 算出"要显示几个 9 才能把这一次未命中和满命中区分开"。
 */

/**
 * 把 `cacheRead / denominator` 换成精确的百分比整数单位（下界）。
 *
 * 0 位精度：返回 0..100，单位是 1%
 * 1 位精度：返回 0..1000，单位是 0.1%
 *
 * 用二分而不是 `Math.floor(x * 100)`：后者在浮点上会出
 * `0.29 * 100 = 28.999999999999996` 这类结果，floor 之后少 1。
 * 二分用整数比较，不碰浮点。
 */
function roundedPercentUnits(
  cacheReadTokens: number,
  denominator: number,
  decimalPlaces: 0 | 1,
): number {
  const scale = (decimalPlaces === 0 ? 1 : 10) * 100;
  const doubledScale = scale * 2;
  const denominatorQuotient = Math.floor(denominator / doubledScale);
  const denominatorRemainder = denominator % doubledScale;

  let lower = 0;
  let upper = scale;
  while (lower < upper) {
    const candidate = Math.floor((lower + upper + 1) / 2);
    const factor = candidate * 2 - 1;
    const bound =
      factor * denominatorQuotient + Math.ceil((factor * denominatorRemainder) / doubledScale);
    if (cacheReadTokens >= bound) lower = candidate;
    else upper = candidate - 1;
  }
  return lower;
}

/** 百分比单位 → 显示文本。`0` 位直接输出整数；`1` 位时 units 是十倍值。 */
function displayPercentUnits(units: number, decimalPlaces: 0 | 1): string {
  if (decimalPlaces === 0) return String(units);
  const whole = Math.floor(units / 10);
  const tenths = units % 10;
  return tenths === 0 ? String(whole) : `${whole}.${tenths}`;
}

/**
 * 缓存命中率文本。
 *
 * @param cacheReadTokens 命中缓存的 prompt token（精确整数）
 * @param promptTokens    prompt 侧总量（精确整数，**不含 output**）
 * @param decimalPlaces   常规精度。会被进位到 100 的部分命中会自动加够位数。
 * @returns 带 `%` 的文本；没有 prompt 输入时返回 `'—'`
 */
export function formatCacheHitPercent(
  cacheReadTokens: number,
  promptTokens: number,
  decimalPlaces: 0 | 1 = 0,
): string {
  // ⚠️⚠️ `<= 0` 而不是 `=== 0`。
  //
  //     脏数据可以让 `promptTokens` 变成负数（上游给负的 prompt_tokens，
  //     或者前端自己算出了负数）。原判断漏了负数，于是往下走，
  //     `missedInputTokens = prompt - read` 也是负数 —— 见下一段的死循环。
  if (!Number.isFinite(promptTokens) || promptTokens <= 0) return '—';

  // ⚠️ `cacheReadTokens` 不是有限数（NaN / Infinity）时也算"没有数据"。
  //    原先这里写成 `... || cacheReadTokens <= 0 → 返回 '0%'`，NaN 走
  //    `<= 0` 为假的分支会掉到下面，最后输出一个没有依据的 `0%`。
  //    「算不出来」和「算出来是 0%」必须分开 —— 前者显示「—」。
  if (!Number.isFinite(cacheReadTokens)) return '—';

  const missedInputTokens = promptTokens - cacheReadTokens;
  // 真的全命中：不带小数点（照 DSH 的裸 "100"）
  if (missedInputTokens === 0) return '100%';

  // ⚠️⚠️ `missedInputTokens` 为负 = `cacheRead > prompt`，这份数据自相矛盾
  //     （缓存读取量不可能超过 prompt 总量）。
  //
  //     原实现只判了 `=== 0`，负数会一路走到下面的 `while`：
  //         scaledDoubleGap = 负数 * 200   →  负数
  //         while (负数 <= denominatorTens) →  **永远为真**
  //         scaledDoubleGap *= 10          →  负数越乘越小，还是负数
  //     → **无限循环，整个页面卡死**。不是"显示错数字"，是浏览器线程被占满。
  //
  //     这种输入不该出现，但它是**外部数据**（上游 response body），
  //     一个纯格式化函数被脏数据卡死浏览器是不能接受的失败模式。
  //     按"缓存全命中"处理：这是唯一不会编造未命中量的读法。
  if (cacheReadTokens <= 0) {
    return missedInputTokens === 0 ? '100%' : '0%';
  }
  if (missedInputTokens < 0) return '100%';

  const roundedUnits = roundedPercentUnits(cacheReadTokens, promptTokens, decimalPlaces);
  const full = decimalPlaces === 0 ? 100 : 1000;
  if (roundedUnits < full) return `${displayPercentUnits(roundedUnits, decimalPlaces)}%`;

  // ---- 会撞到 100%：改用能区分出这次未命中的位数 ----
  let distinguishingPlaces = 1;
  let scaledDoubleGap = missedInputTokens * 200;
  const denominatorTens = Math.floor(promptTokens / 10);
  while (scaledDoubleGap <= denominatorTens) {
    scaledDoubleGap *= 10;
    distinguishingPlaces += 1;
  }

  const denominatorOnes = promptTokens % 10;
  let roundedLoss = 5;
  for (let loss = 1; loss < 5; loss += 1) {
    const factor = loss * 2 + 1;
    const threshold = factor * denominatorTens + Math.floor((factor * denominatorOnes) / 10);
    if (scaledDoubleGap <= threshold) {
      roundedLoss = loss;
      break;
    }
  }

  return `99.${'9'.repeat(distinguishingPlaces - 1)}${10 - roundedLoss}%`;
}
