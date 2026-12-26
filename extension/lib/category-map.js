/**
 * 类目匹配器 - 中文商品类目 → WB 类目
 *
 * v1.1.0 起改版：直接复用上品帮 ERP 后台的 WB 全量类目树（lib/wb-tree.js，
 * 83 个一级 / 6924 个二级，二级即 WB subject，自带 subjectID）。
 * 搜索命中即带 subject_id + subject_root_id，可直接上架，无需再补 ID。
 *
 * 类目数据来源：上品帮 ERP wb.shopbang.cn/resources/docs/js/wbcategory.js
 * （官方 ERP 上架页「系统推荐类目」下拉用的就是这份数据）
 *
 * 四级匹配策略：
 *  1. 自定义映射（chrome.storage，用户/AI 推荐选定后记忆，同类目商品沿用）
 *  2. WB_TREE 精确名匹配（表格类目名 === 二级类目名）
 *  3. WB_TREE 包含匹配（表格类目名 ⊂ 二级类目名，取最短名最贴近者）
 *  4. 分词匹配（按标点/常见词切开，任一段命中）
 * 都失败 → status 'manual'，弹面板让用户搜索或 AI 推荐
 */
const CategoryMapper = {
  /** 一级 id → 一级名 索引（懒构建） */
  _rootIdx: null,
  /** 全部二级类目扁平索引 [{id, name, subjectID, rootId, rootName}]（懒构建） */
  _flat: null,

  /** 构建扁平索引 */
  buildIndex() {
    if (this._flat) return;
    const flat = [];
    const rootIdx = {};
    const tree = (typeof WB_TREE !== 'undefined') ? WB_TREE : [];
    for (const c1 of tree) {
      rootIdx[c1.id] = c1.name;
      for (const c2 of (c1.children || [])) {
        flat.push({
          id: c2.id,
          name: c2.name,
          subjectID: c2.subjectID || c2.id,
          rootId: c1.id,
          rootName: c1.name
        });
      }
    }
    this._flat = flat;
    this._rootIdx = rootIdx;
  },

  /** 中文类目名归一化 */
  normalizeCn(name) {
    return String(name || '').trim().replace(/\s+/g, '').replace(/，/g, ',').replace(/、/g, ',');
  },

  /**
   * 中文/俄文关键词 → WB 全量类目搜索（6924 个二级类目）
   * @returns {Array<{subjectId, subjectRootId, path, name, rootName, score}>}
   */
  search(keyword) {
    this.buildIndex();
    const kw = String(keyword || '').trim().toLowerCase();
    if (!kw || kw.length < 1) return [];
    const results = [];
    for (const c of this._flat) {
      const nameLow = c.name.toLowerCase();
      const rootLow = c.rootName.toLowerCase();
      let score = 0;
      if (nameLow === kw) score = 100;                       // 二级名全等
      else if (nameLow.includes(kw)) {
        // 包含比例越高越纯（"护肤霜"⊂"宠物护肤霜" 比例 0.6，会排在更纯的名称后）
        score = 60 + Math.round(40 * kw.length / nameLow.length);
      }
      else if (rootLow === kw) score = 55;                   // 一级名全等
      else if (rootLow.includes(kw)) score = 35;             // 一级名包含
      else if (kw.includes(nameLow) && nameLow.length >= 2) score = 30; // 输入包含类目名
      else if (nameLow.length >= 2 && kw.length >= 2 && nameLow.endsWith(kw[kw.length - 1]) && /[霜油膜灯垫剪罩杯刷]/.test(kw[kw.length - 1])) score = 45; // 品类后缀字匹配（护肤霜→面霜）
      if (score > 0) {
        results.push({
          subjectId: c.subjectID,
          subjectRootId: c.rootId,
          path: c.rootName + ' / ' + c.name,
          name: c.name,
          rootName: c.rootName,
          score
        });
      }
    }
    // 分数相同时短名优先（更贴近），最多 30 个
    return results
      .sort((a, b) => b.score - a.score || a.name.length - b.name.length)
      .slice(0, 30);
  },

  /** 通过 subject_id 反查路径（getWbCard 拿到俄文类目时显示中文路径） */
  pathBySubjectId(subjectId) {
    this.buildIndex();
    const hit = this._flat.find(c => c.subjectID === subjectId);
    return hit ? hit.rootName + ' / ' + hit.name : '';
  },

  /** 获取自定义映射（chrome.storage.local） */
  async getCustomMap() {
    return new Promise(resolve => {
      chrome.storage.local.get('wb_custom_category_map', r => {
        resolve(r.wb_custom_category_map || {});
      });
    });
  },

  /** 保存自定义映射 */
  async setCustom(cnName, mapping) {
    const map = await this.getCustomMap();
    map[cnName] = mapping;
    return new Promise(resolve => {
      chrome.storage.local.set({ wb_custom_category_map: map }, () => resolve(map));
    });
  },

  /**
   * 匹配单个商品类目（自定义映射 → 全量树精确/模糊匹配）
   * @returns {Promise<{status: string, subjectId?: number, subjectRootId?: number, path?: string, candidates?: Array, message?: string}>}
   *   status: 'custom'(记忆映射) | 'exact'(树精确命中，可自动用) | 'fuzzy'(有相似候选，需用户确认) | 'manual'(无候选)
   *   注意：fuzzy 不自动应用（如"护肤霜"会模糊到"宠物护肤霜"，必须人工确认避免错配），
   *   只返回 candidates 供面板一键选择；exact 才直接带 subjectId。
   */
  async match(cnName) {
    const norm = this.normalizeCn(cnName);
    if (!norm) return { status: 'manual', message: '表格无类目信息' };

    // 1. 自定义映射（含搜索/AI 推荐/WB 链接选定的 subject_id）
    const custom = await this.getCustomMap();
    if (custom[norm] && custom[norm].subjectId) {
      return {
        status: 'custom',
        subjectId: custom[norm].subjectId,
        subjectRootId: custom[norm].subjectRootId || null,
        path: custom[norm].path || '',
        message: '已记住的映射'
      };
    }

    // 2. 全量树精确匹配（唯一可信，直接应用）
    this.buildIndex();
    const exact = this._flat.find(c => c.name === norm);
    if (exact) {
      return {
        status: 'exact',
        subjectId: exact.subjectID,
        subjectRootId: exact.rootId,
        path: exact.rootName + ' / ' + exact.name,
        message: 'WB类目库精确匹配'
      };
    }

    // 3. 包含匹配（仅作候选提示，不自动应用——避免"护肤霜"误配"宠物护肤霜"）
    const candidates = this.search(norm)
      .filter(c => c.score >= 60)
      .slice(0, 10);
    if (candidates.length) {
      return {
        status: 'fuzzy',
        candidates,
        message: `WB类目库有 ${candidates.length} 个相似类目，请确认选择（如「${candidates[0].path}」）`
      };
    }

    // 4. 分词匹配（按 , 、 / 空格 切开，任一段命中）
    const segs = norm.split(/[,，、/\s]+/).filter(s => s.length >= 2);
    if (segs.length) {
      const segHits = [];
      for (const seg of segs) {
        for (const c of this._flat) {
          if (c.name.includes(seg)) {
            segHits.push({
              subjectId: c.subjectID,
              subjectRootId: c.rootId,
              path: c.rootName + ' / ' + c.name,
              name: c.name,
              rootName: c.rootName,
              score: 50
            });
          }
        }
      }
      if (segHits.length) {
        return {
          status: 'fuzzy',
          candidates: segHits.slice(0, 10),
          message: `WB类目库分词匹配到 ${segHits.length} 个候选，请确认选择`
        };
      }
    }

    return { status: 'manual', message: `类目「${cnName}」在 WB 类目库无匹配，请搜索本地类目库或查询 WB 同类商品` };
  }
};
