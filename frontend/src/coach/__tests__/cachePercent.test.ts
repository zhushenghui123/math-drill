/**
 * 缓存命中率格式化：DSH 完整算法的移植验证。
 *
 * ## 这个文件替换掉了我原先"自己封顶 99.9%"的实现
 *
 * 外审抓出旧实现两处错误：
 *   1. `pct > ceiling` 漏了 `=` → 精确中点 99.5% 进位成 100%
 *   2. 截断成 99.9% → 99.97% 与 99.90% 同显，失效率差 3.3 倍
 *
 * 这个文件逐条钉死这两点，并覆盖原算法的分支。
 */

import { describe, expect, it } from 'vitest';
import { formatCacheHitPercent } from '../cachePercent';

describe('满命中', () => {
  it('真的全命中显示 100%（不带小数）', () => {
    expect(formatCacheHitPercent(1000, 1000, 0)).toBe('100%');
    expect(formatCacheHitPercent(1000, 1000, 1)).toBe('100%');
  });

  it('只要差一个 token 就不是 100%', () => {
    expect(formatCacheHitPercent(999, 1000, 0)).not.toBe('100%');
    expect(formatCacheHitPercent(9999, 10000, 1)).not.toBe('100%');
  });
});

describe('★ 边界：会进位到 100 的情况', () => {
  it('精确中点 99.5% 不进位（外审抓出的 >= 漏写）', () => {
    // 199/200 = 99.5% 整
    const out = formatCacheHitPercent(199, 200, 0);
    expect(out).toBe('99.5%');
    expect(out).not.toBe('100%');
  });

  it('99.95% 在 1 位精度下不透支到 100.0%', () => {
    const out = formatCacheHitPercent(1999, 2000, 1);
    expect(out).toBe('99.95%');
    expect(out).not.toBe('100.0%');
  });

  it('★ 高命中场景能区分出不同的失效率（旧实现做不到）', () => {
    // 旧实现：两者都显示 99.9%，用户看不出 3.3 倍差别
    const a = formatCacheHitPercent(999_700, 1_000_000, 0); // 失 300
    const b = formatCacheHitPercent(999_900, 1_000_000, 0); // 失 100
    expect(a).toBe('99.97%');
    expect(b).toBe('99.99%');
    expect(a).not.toBe(b);
  });

  it('越接近满命中，显示的位数越多', () => {
    const values = [
      formatCacheHitPercent(999_999, 1_000_000, 0),
      formatCacheHitPercent(999_999_999, 1_000_000_000, 0),
    ];
    // 两者都不是 100%，且位数随样本增大而增加
    for (const v of values) {
      expect(v).not.toBe('100%');
      expect(v.startsWith('99.')).toBe(true);
    }
    // 分母越大，能区分的位数越多（第二个的 9 更多）
    const nines = (s: string) => (s.match(/9/g) ?? []).length;
    expect(nines(values[1]!)).toBeGreaterThan(nines(values[0]!));
  });
});

describe('常规区间', () => {
  it('0 命中显示 0%', () => {
    expect(formatCacheHitPercent(0, 1000, 0)).toBe('0%');
    expect(formatCacheHitPercent(0, 1000, 1)).toBe('0%');
  });

  it('1 位精度：整数时省略小数点', () => {
    expect(formatCacheHitPercent(500, 1000, 1)).toBe('50%');
    expect(formatCacheHitPercent(978, 1000, 1)).toBe('97.8%');
  });

  it('真实帧：1280/1367 = 93.6%', () => {
    expect(formatCacheHitPercent(1280, 1367, 1)).toBe('93.6%');
    expect(formatCacheHitPercent(1280, 1367, 0)).toBe('94%');
  });

  it('截图帧：1571002624/1606075820 = 97.8%', () => {
    expect(formatCacheHitPercent(1_571_002_624, 1_606_075_820, 0)).toBe('98%');
    expect(formatCacheHitPercent(1_571_002_624, 1_606_075_820, 1)).toBe('97.8%');
  });
});

describe('无输入', () => {
  it('分母为 0 返回 —（不是 0% 或 NaN%）', () => {
    expect(formatCacheHitPercent(0, 0, 0)).toBe('—');
    expect(formatCacheHitPercent(0, 0, 1)).toBe('—');
    // 分子非零但分母为 0 也返回 —
    expect(formatCacheHitPercent(100, 0, 0)).toBe('—');
  });
});

describe('★ 绝不在非满命中时输出 100（不变量）', () => {
  it('穷举一批接近满命中的比例，没有一个显示 100%', () => {
    const cases: Array<[number, number]> = [
      [999, 1000],
      [9999, 10000],
      [99999, 100000],
      [999999, 1000000],
      [199, 200],
      [1999, 2000],
      [9997, 10000],
      [99999, 100000],
    ];
    for (const [read, total] of cases) {
      for (const d of [0, 1] as const) {
        const out = formatCacheHitPercent(read, total, d);
        expect(out, `${read}/${total} @${d}位`).not.toBe('100%');
        expect(out, `${read}/${total} @${d}位`).not.toBe('100.0%');
      }
    }
  });
});

// ============================================================
// 脏数据：绝不能卡死浏览器
// ============================================================

describe('★ 脏数据不能把浏览器卡死', () => {
  /*
   * 这些输入**不该出现**（cache_read > prompt 自相矛盾），但它们来自
   * 上游 response body —— 外部数据。一个纯格式化函数被脏数据卡死
   * 浏览器线程是不能接受的失败模式：不是"数字显示错了"，
   * 是整个页面失去响应。
   *
   * 变异验证：删掉 `if (missedInputTokens < 0) return '100%';`，
   * 下面的用例会**永不返回**（vitest 5 秒超时红）。
   */

  it('cache_read > prompt 时不死循环（这是原来那条无限循环的入口）', () => {
    // missed = 100 - 1280 = -1180（负数）
    const out = formatCacheHitPercent(1280, 100, 0);
    expect(['100%', '—']).toContain(out);
  });

  it('prompt 为负数时不死循环、不显示负百分比', () => {
    for (const d of [0, 1] as const) {
      const out = formatCacheHitPercent(0, -500, d);
      expect(out).toBe('—');
    }
  });

  it('NaN / Infinity 不炸', () => {
    expect(formatCacheHitPercent(Number.NaN, 100, 0)).toBe('—');
    expect(formatCacheHitPercent(10, Number.NaN, 0)).toBe('—');
    expect(formatCacheHitPercent(10, Number.POSITIVE_INFINITY, 0)).toBe('—');
    expect(formatCacheHitPercent(Number.NaN, 100, 1)).toBe('—');
  });

  it('cache_read 为负时按 0% 处理（不编造命中）', () => {
    expect(formatCacheHitPercent(-100, 1000, 0)).toBe('0%');
  });

  it('prompt 为 0 且 cache_read 为 0 → —（没有输入，谈不上命中率）', () => {
    expect(formatCacheHitPercent(0, 0, 0)).toBe('—');
  });
});
