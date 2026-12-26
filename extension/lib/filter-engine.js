/**
 * 过滤引擎 - 退货取消率阈值过滤（可调）+ 辅助过滤条件
 * 主过滤：退货取消率 ≤ 阈值（用户核心诉求：自动屏蔽退货率高的、取消率高的产品）
 * 辅助过滤（可选开关，默认关闭）：
 *   - 成交率 ≥ 阈值
 *   - 商品评分 ≥ 阈值
 *   - 月销量 ≥ 阈值
 */
const FilterEngine = {
  /**
   * 对商品列表应用过滤规则
   * @param {Array} products 标准商品对象数组
   * @param {Object} settings 过滤设置
   *   { returnRate: 10, dealRate: 0, rating: 0, minSales: 0, blockNoReturnData: false }
   * @returns {Array} 每项 { product, passed, reasons: string[] }
   */
  apply(products, settings) {
    const s = Object.assign({ returnRate: 10, dealRate: 0, rating: 0, minSales: 0, blockNoReturnData: false }, settings || {});
    return products.map(p => {
      const reasons = [];
      // 主过滤：退货取消率
      if (p.returnRate === null || p.returnRate === undefined) {
        if (s.blockNoReturnData) reasons.push(`无退货取消率数据`);
      } else if (p.returnRate > s.returnRate) {
        reasons.push(`退货取消率 ${p.returnRate}% > 阈值 ${s.returnRate}%`);
      }
      // 辅助过滤
      if (s.dealRate > 0) {
        if (p.dealRate === null || p.dealRate === undefined) reasons.push('无成交率数据');
        else if (p.dealRate < s.dealRate) reasons.push(`成交率 ${p.dealRate}% < 阈值 ${s.dealRate}%`);
      }
      if (s.rating > 0) {
        if (p.rating === null || p.rating === undefined) reasons.push('无评分数据');
        else if (p.rating < s.rating) reasons.push(`评分 ${p.rating} < 阈值 ${s.rating}`);
      }
      if (s.minSales > 0) {
        if (p.monthSales === null || p.monthSales === undefined) reasons.push('无月销量数据');
        else if (p.monthSales < s.minSales) reasons.push(`月销量 ${p.monthSales} < 阈值 ${s.minSales}`);
      }
      return { product: p, passed: reasons.length === 0, reasons };
    });
  },

  /** 统计摘要 */
  summarize(results) {
    const total = results.length;
    const passed = results.filter(r => r.passed).length;
    const blocked = total - passed;
    return { total, passed, blocked };
  }
};
