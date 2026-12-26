/**
 * 表格解析器 - 将选品表格（Ozon/MPSTATS 导出格式）转为标准商品对象
 * 依赖：lib/xlsx.full.min.js (SheetJS)
 */
const TableParser = {
  /** 列名模糊匹配规则：标准字段 -> 表头关键词（任一命中即匹配，按顺序优先） */
  COLUMN_RULES: [
    { key: 'categoryCn', match: ['商品类目'], not: ['链接'] },
    { key: 'nameRu', match: ['商品名称'], not: ['中文'] },
    { key: 'nameCn', match: ['商品名称（中文）', '中文名称', '名称（中文'] },
    { key: 'vendorCode', match: ['WB卖家货号', 'WB货号', 'vendorCode'] },
    { key: 'productId', match: ['商品ID', 'SKU', '货号'] },
    { key: 'productUrl', match: ['商品链接', '产品链接'], not: [] },
    { key: 'imageUrl', match: ['商品图片', '产品图片', '主图'] },
    { key: 'brand', match: ['品牌'] },
    { key: 'price', match: ['销售价格', '售价', '价格（卢布）', '价格(卢布)', '商品价格（₽）', '商品价格(₽)'] },
    { key: 'minPrice', match: ['最低价'] },
    { key: 'followCount', match: ['跟卖人数', '竞品数量'] },
    { key: 'rating', match: ['商品评分', '评分'] },
    { key: 'reviews', match: ['评价次数', '评价数', '评论数'] },
    { key: 'monthSales', match: ['月销量', '月销售件数'] },
    { key: 'monthRevenue', match: ['月销售额'] },
    { key: 'dealRate', match: ['成交率'] },
    { key: 'returnRate', match: ['退货取消率', '退货率', '取消率'] },
    { key: 'commissionFbp', match: ['FBP在 1501', 'FBP佣金'] },
    { key: 'shipMode', match: ['发货模式'] },
    { key: 'deliveryDays', match: ['配送时间', '配送天数'] },
    { key: 'volume', match: ['商品体积', '体积'] },
    { key: 'packLength', match: ['包装长', '长(mm)'] },
    { key: 'packWidth', match: ['包装宽', '宽(mm)'] },
    { key: 'packHeight', match: ['包装高', '高(mm)'] },
    { key: 'packWeight', match: ['包装重量', '重量(g)', '重量'] },
    { key: 'sourceUrl', match: ['货源地址', '货源链接'] },
    { key: 'sourceRemark', match: ['货源备注'] },
    // —— v1.3.0 新增：采集表压缩扩展列（上品帮导出，zlib+base64，eJx 开头）——
    // d1=俄语商品简介（描述） i1=全部图片数组 v1=视频 r1=富文本详情
    { key: 'description', match: ['简介', '商品描述', '描述', 'Описание', 'description', 'd1'] },
    { key: 'imagesPack', match: ['i1', '图片集', '图片数组', '全部图片', '图集'] },
    { key: 'videoPack', match: ['v1', '视频'] },
    { key: 'richPack', match: ['r1', '富文本', 'richContent', '商品详情'] }
  ],

  /** 宽松兜底规则（第一轮未命中时使用） */
  FALLBACK_RULES: [
    { key: 'categoryCn', match: ['类目'], not: ['链接', 'ID'] }
  ],

  /** 根据表头行推断列索引映射 */
  detectColumns(headers) {
    const map = {};
    const used = {};
    const tryMatch = rule => {
      for (let i = 0; i < headers.length; i++) {
        if (used[i]) continue;
        const h = String(headers[i] || '').trim();
        if (!h) continue;
        if (rule.not && rule.not.some(n => h.includes(n))) continue;
        if (rule.match.some(k => h.includes(k))) {
          map[rule.key] = i;
          used[i] = true;
          return true;
        }
      }
      return false;
    };
    // 第一轮：精确规则
    for (const rule of this.COLUMN_RULES) tryMatch(rule);
    // 第二轮：宽松兜底（补空缺字段）
    for (const rule of this.FALLBACK_RULES) {
      if (map[rule.key] === undefined) tryMatch(rule);
    }
    return map;
  },

  /**
   * v1.4.3：图片 URL 归一化
   * Ozon/ozonstatic 的 CDN 支持尺寸段，如
   *   https://ir.ozone.ru/s3/multimedia-1-p/wc500/14522720425.jpg   （宽 500，只有 27KB）
   *   https://ir.ozone.ru/s3/multimedia-1-p/14522720425.jpg        （原图 900×1200）
   * 「主图」列导出的往往是 wc500 缩略图，WB 主图要求 ≥700×900，必须还原成全尺寸。
   */
  /**
   * v1.4.7：Ozon 图片 CDN 域名统一到 ir.ozone.ru
   * 实测（2026-10-21 那批 177 条上架记录）：
   *   ir.ozone.ru          → 53 条，WB 图片下载失败 0 条（0%）
   *   ir-20.ozonstatic.cn  → 124 条，WB 图片下载失败 21 条（16.9%）
   *   失败回执：Не удалось выполнить загрузку медиафайла: скачивание файла по ссылке 'https://ir-20.ozonstatic.cn/...'
   * 两个域名是同一 CDN 的两个入口，path 完全通用（实测同 URL 改写后 content-length 一致）。
   * 但 ozonstatic.cn 是 .cn 域名，WB 俄罗斯服务器抓取不稳定 → 图片全丢，只剩主图。
   */
  fixOzonImageHost(u) {
    const s = String(u == null ? '' : u);
    // ir-20.ozonstatic.cn / ir-1.ozonstatic.cn / cdn1.ozone.ru ... → ir.ozone.ru
    return s.replace(/^https?:\/\/(?:[a-z0-9-]+\.)*ozonstatic\.cn\//i, 'https://ir.ozone.ru/')
      .replace(/^https?:\/\/(?:cdn\d*|cdn-[a-z0-9]+)\.ozone\.ru\//i, 'https://ir.ozone.ru/');
  },

  normalizeImageUrl(u) {
    const s = String(u == null ? '' : u).trim();
    if (!/^https?:\/\//i.test(s)) return s;
    // WB basket URLs require the size directory (/images/big/1.webp).
    if (!/^https?:\/\/(?:[\w-]+\.)*(?:ozone\.ru|ozonstatic\.cn)\//i.test(s)) return s;
    return this.fixOzonImageHost(
      s
        // 先清掉尾随查询串（?w=500 / #hash），否则下面的尺寸段正则匹配不到行尾
        .replace(/(\.(?:jpe?g|png|webp|gif))[?#][^#]*$/i, '$1')
        // /wc500/14522720425.jpg → /14522720425.jpg（仅当尺寸段后面紧跟文件名时）
        .replace(/\/(?:wc\d+|c\d+|ic\d+x\d+|big|small)\/(?=\d+\.(?:jpe?g|png|webp|gif)$)/i, '/')
    );
  },

  /**
   * v1.4.3：构造完整画廊数组，**主图固定在第 0 位**
   * 采集表的「商品图片」列 = Ozon 画廊第 1 张（主图）；
   * i1 压缩列 = 画廊第 2 张及以后（**不含主图**，实测 2026-10-19 用 Ozon 原链接核对：
   *   画廊 [14522720425(主图), 14522714264, 14522712508 …]
   *   i1   = [14522714264, 14522712508 …]  ← 从第 2 张开始)
   * 因此不能用 i1[0] 当主图，否则 WB 主图变成「原链接第二张图」，真正的主图整张丢失。
   * 返回去重后的全尺寸数组，[0] 永远是最优先的主图。
   */
  buildGallery(imageUrl, imagesAll, primaryImage) {
    const out = [];
    // v1.4.6：i1 展开后可能是对象数组 [{url}|{src}|{image}|{img}|{original}]，这里也要认
    const flat = [];
    (Array.isArray(imagesAll) ? imagesAll : []).forEach(it => {
      let u = it;
      if (it && typeof it === 'object') u = it.url || it.src || it.image || it.img || it.original || '';
      flat.push(u);
    });
    const push = u => {
      const v = this.normalizeImageUrl(u);
      if (/^https?:\/\//i.test(v) && out.indexOf(v) === -1) out.push(v);
    };
    push(imageUrl);                                   // 1) 主图列（最高优先）
    flat.forEach(push);                               // 2) i1 附加图
    push(primaryImage);                               // 3) 兜底
    return out;
  },

  /**
   * 解压上品帮采集表的压缩列：zlib(deflate) + base64，字符串以 eJx 开头
   * 返回：JSON 解析后的对象/数组/字符串；非压缩或失败返回 null
   * 依赖：lib/pako.min.js（popup.html 已引入）
   */
  decodeZb(v) {
    const s = String(v == null ? '' : v).trim();
    if (!/^e[AJFN]/.test(s)) return null;
    try {
      const bin = atob(s);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      if (typeof pako === 'undefined' || !pako.inflate) return null;
      const raw = pako.inflate(bytes);
      let txt;
      if (typeof TextDecoder !== 'undefined') txt = new TextDecoder().decode(raw);
      else { txt = ''; for (let i = 0; i < raw.length; i++) txt += String.fromCharCode(raw[i]); }
      try { return JSON.parse(txt); } catch (e) { return txt; }
    } catch (e) {
      return null;
    }
  },

  /** 数字清洗：去空格、%、逗号，转 number；失败返回 null */
  num(v) {
    if (v === null || v === undefined || v === '') return null;
    if (typeof v === 'number') return v;
    let s = String(v).replace(/[%\s,]/g, '').replace(',', '.');
    // 处理 "1 234" 千分位空格已在上面去掉
    const n = parseFloat(s);
    return isNaN(n) ? null : n;
  },

  /** 解析 ArrayBuffer（xlsx 文件） */
  async parseFile(file, expectedSource) {
    const buf = await file.arrayBuffer();
    const wb = XLSX.read(buf, { type: 'array' });
    const ws = wb.Sheets[wb.SheetNames[0]];
    const rows = XLSX.utils.sheet_to_json(ws, { header: 1, defval: '', raw: true });
    if (!rows.length) throw new Error('表格为空');

    // 找表头行（跳过可能的标题行：第一行非空单元格少于 5 个时向下找）
    let headerIdx = 0;
    for (let i = 0; i < Math.min(5, rows.length); i++) {
      const nonEmpty = rows[i].filter(c => String(c).trim() !== '').length;
      if (nonEmpty >= 5) { headerIdx = i; break; }
    }

    const headers = rows[headerIdx].map(h => String(h || '').trim());
    const colMap = this.detectColumns(headers);
    const isWb = headers.includes('formData') || headers.some(h => /^formData_\d+$/.test(h)) ||
      (headers.includes('SPU ID') && headers.includes('SKU 数量'));
    if (expectedSource === 'wb' && !isWb) throw new Error('请选择上品帮 WB 商品采集表（含 formData 列）。');
    if (expectedSource === 'ozon' && isWb) throw new Error('请从工作台「WB 采集上架至 WB」入口导入该表。');
    if (isWb) return WbWorkbook.parse(headers, rows, headerIdx, colMap);

    const products = [];
    for (let r = headerIdx + 1; r < rows.length; r++) {
      const row = rows[r];
      if (!row || row.filter(c => String(c).trim() !== '').length === 0) continue;
      const g = k => (colMap[k] !== undefined && row[colMap[k]] !== undefined) ? row[colMap[k]] : '';
      const nameRu = String(g('nameRu')).trim();
      if (!nameRu) continue; // 无标题的行跳过

      // —— v1.3.0：描述/多图/视频/富文本（优先取压缩列，回退普通列）——
      // 1) 描述：d1 解压 → 俄语简介；否则取普通「简介/描述」列文本
      const descZ = this.decodeZb(g('description'));
      const description = descZ !== null ? String(descZ).trim() : String(g('description')).trim();
      // 2) 图片：i1 解压 → 图片数组；无则回退单张主图列
      const imgPack = this.decodeZb(g('imagesPack'));
      // v1.4.6：兼容 i1 存成对象数组的情况（[{url}] / [{src}] / [{image}]）。
      // 之前只认字符串数组，对象条目会被整条过滤掉 → 结果只有 1 张主图（用户反馈的现象之一）。
      let imagesAll = [];
      if (Array.isArray(imgPack)) {
        for (const it of imgPack) {
          let u = it;
          if (it && typeof it === 'object') u = it.url || it.src || it.image || it.img || it.original || '';
          u = this.normalizeImageUrl(String(u || '').trim());
          if (/^https?:\/\//i.test(u)) imagesAll.push(u);
        }
      } else if (typeof imgPack === 'string' && /^https?:\/\//i.test(imgPack)) {
        imagesAll = [this.normalizeImageUrl(imgPack.trim())];
      }
      const imageUrl = String(g('imageUrl')).trim();
      // v1.4.3：主图只认「商品图片」列；i1 是画廊第 2 张起，不能当主图。
      // 统一还原全尺寸并把主图放到第 0 位（buildGallery 内部去重）。
      const gallery = this.buildGallery(imageUrl, imagesAll, '');
      imagesAll = gallery;
      const primaryImage = gallery.length ? gallery[0] : '';
      // 3) 视频：v1 解压 → [{url, coverUrl}]
      const vPack = this.decodeZb(g('videoPack'));
      let videoUrl = '';
      if (Array.isArray(vPack) && vPack[0]) videoUrl = String(vPack[0].url || vPack[0].coverUrl || '').trim();
      else if (typeof vPack === 'string' && /^https?:\/\//i.test(vPack)) videoUrl = vPack;
      if (!videoUrl) {
        const rawV = String(g('videoPack')).trim();
        if (/^https?:\/\//i.test(rawV)) videoUrl = rawV;
      }
      // 4) 富文本：r1 解压 → 原样 JSON 字符串（供简介后缀/详情使用）
      const richPack = this.decodeZb(g('richPack'));
      const richContent = richPack !== null
        ? (typeof richPack === 'string' ? richPack : JSON.stringify(richPack))
        : '';

      products.push({
        description,
        imagesAll,
        primaryImage,
        videoUrl,
        richContent,
        rowIndex: r + 1,
        categoryCn: String(g('categoryCn')).trim(),
        nameRu,
        nameCn: String(g('nameCn')).trim(),
        productId: String(g('productId')).trim(),
        vendorCode: String(g('vendorCode')).trim(),
        unsafeProductId: [g('productId'), g('vendorCode')].some(v => typeof v === 'number' && (!Number.isSafeInteger(v) || String(v).length > 15)),
        productUrl: String(g('productUrl')).trim(),
        imageUrl: String(g('imageUrl')).trim(),
        brand: String(g('brand')).trim(),
        price: this.num(g('price')),
        minPrice: this.num(g('minPrice')),
        followCount: this.num(g('followCount')),
        rating: this.num(g('rating')),
        reviews: this.num(g('reviews')),
        monthSales: this.num(g('monthSales')),
        monthRevenue: this.num(g('monthRevenue')),
        dealRate: this.num(g('dealRate')),
        returnRate: this.num(g('returnRate')),
        shipMode: String(g('shipMode')).trim(),
        deliveryDays: this.num(g('deliveryDays')),
        packLength: this.num(g('packLength')),
        packWidth: this.num(g('packWidth')),
        packHeight: this.num(g('packHeight')),
        packWeight: this.num(g('packWeight')),
        sourceUrl: String(g('sourceUrl')).trim(),
        sourceRemark: String(g('sourceRemark')).trim(),
        raw: row
      });
    }
    // 统计新增字段命中情况，便于在界面提示"已识别简介/多图"
    const stat = {
      desc: products.filter(p => p.description).length,
      multiImg: products.filter(p => p.imagesAll.length > 1).length,
      video: products.filter(p => p.videoUrl).length,
      rich: products.filter(p => p.richContent).length
    };
    return { headers, colMap, products, totalRows: rows.length - headerIdx - 1, extraStat: stat };
  }
};
