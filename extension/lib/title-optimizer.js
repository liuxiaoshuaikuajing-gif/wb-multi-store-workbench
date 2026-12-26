/**
 * 标题优化器 - 将俄文商品标题优化为 WB 规范（≤60 字符）
 * WB 商品名称（наименование）字段上限 60 字符。
 * 策略：
 *  1. 清理（压缩空白/去异常符号）
 *  2. ≤60 字符直接通过
 *  3. >60 字符智能截断：
 *     a. 长尾模式截断（去掉 "используется для..." 这类描述性长尾）
 *     b. 句子/分句边界截断（. ; , 等）
 *     c. 词边界截断（保证不切半单词）
 *     d. 兜底硬截断到 60
 */
const TitleOptimizer = {
  MAX_LEN: 60,

  /** 长尾引导词/短语（命中后其后的内容视为可砍长尾） */
  TAIL_PATTERNS: [
    /[,.;:]?\s*(используется|применяется|подходит|работает|можно|предназначен|предназначено|обеспечивает|который|которая|которые|отлично|идеально|наиболее|очень|быстро|легко|удобно|качественный|качественная|новый|новая)\s+(для|с|в|на|и|как|чтобы|того|быть)/i
  ],

  /** 清理标题：压缩空白、去首尾、去异常符号 */
  clean(title) {
    let s = String(title || '');
    s = s.replace(/\s+/g, ' ').trim();
    // 去 emoji 及异常符号（保留俄/拉丁字母、数字、常用标点）
    s = s.replace(/[\u{1F000}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE00}-\u{FE0F}\u{2000}-\u{206F}]/gu, '');
    s = s.replace(/["'«»„“”]/g, '');
    s = s.replace(/\s+([,.])/g, '$1'); // 去掉标点前空格
    s = s.replace(/\s+/g, ' ').trim();
    return s;
  },

  /**
   * 优化标题
   * @param {string} title 原始标题
   * @returns {{title: string, original: string, truncated: boolean, strategy: string}}
   */
  optimize(title) {
    const original = String(title || '');
    let s = this.clean(original);
    if (!s) return { title: '', original, truncated: false, strategy: 'empty' };
    if (s.length <= this.MAX_LEN) {
      return { title: s, original, truncated: false, strategy: 'ok' };
    }

    // a. 长尾模式截断
    for (const re of this.TAIL_PATTERNS) {
      const m = s.match(re);
      if (m && m.index > 10 && m.index <= this.MAX_LEN) {
        let cut = s.slice(0, m.index).replace(/[\s,.;:]+$/, '');
        if (cut.length >= 15 && cut.length <= this.MAX_LEN) {
          return { title: cut, original, truncated: true, strategy: 'tail-cut' };
        }
      }
    }

    // b. 句子/分句边界：按分隔符切段，累加到 <= MAX_LEN
    const segments = s.split(/(?<=[.;,!?])\s+/);
    if (segments.length > 1) {
      let acc = '';
      for (const seg of segments) {
        if ((acc + ' ' + seg).trim().length <= this.MAX_LEN) {
          acc = (acc + ' ' + seg).trim();
        } else break;
      }
      if (acc.length >= 15) {
        return { title: acc, original, truncated: true, strategy: 'sentence-cut' };
      }
    }

    // c. 词边界截断
    const words = s.split(' ');
    let acc = '';
    for (const w of words) {
      if ((acc + ' ' + w).trim().length <= this.MAX_LEN - 3) {
        acc = (acc + ' ' + w).trim();
      } else break;
    }
    if (acc.length >= 12) {
      return { title: acc, original, truncated: true, strategy: 'word-cut' };
    }

    // d. 兜底硬截断
    return { title: s.slice(0, this.MAX_LEN), original, truncated: true, strategy: 'hard-cut' };
  }
};
