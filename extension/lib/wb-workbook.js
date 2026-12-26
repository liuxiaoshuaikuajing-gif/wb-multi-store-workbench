// ShopBang WB exports store one SPU per row and its collected nmIDs in formData.
const WbWorkbook = {
  number(value) {
    if (value == null) return null;
    const text = String(value).trim().replace(/\s|₽/g, '').replace(',', '.');
    if (!text) return null;
    const n = Number(text);
    return Number.isFinite(n) ? n : null;
  },

  parse(headers, rows, headerIdx, colMap) {
    const chunkCols = headers.map((name, index) => {
      const match = /^formData(?:_(\d+))?$/.exec(name);
      return match && { part: Number(match[1] || 1), index };
    }).filter(Boolean).sort((a, b) => a.part - b.part);
    if (!chunkCols.length || chunkCols.some((col, i) => col.part !== i + 1)) {
      throw new Error('请检查 formData、formData_2 等分列是否完整。');
    }
    const idCol = headers.indexOf('商品ID');
    if (idCol < 0) throw new Error('WB 采集表缺少「商品ID」列。');
    const products = [];
    let rowCount = 0, missingSkus = 0;
    for (let r = headerIdx + 1; r < rows.length; r++) {
      const row = rows[r];
      if (!row.some(v => String(v).trim())) continue;
      const fail = reason => { throw new Error('第 ' + (r + 1) + ' 行：' + reason); };
      const packed = chunkCols.map(col => row[col.index] || '').join('');
      const data = TableParser.decodeZb(packed);
      if (data?.collect_type !== 'WB' || !Array.isArray(data.goods_arr) || !data.goods_arr.length) {
        fail('无法读取 WB 商品明细，请核对该行的 formData 及续列。');
      }
      if (data.currency_code !== 'RUB') fail('当前定价设置要求源售价为 RUB。');
      const cell = key => row[colMap[key]];
      const repId = String(row[idCol]).trim();
      let representatives = 0;
      for (const g of data.goods_arr) {
        const sourceId = g?.goods_id ?? g?.nm_id;
        const productId = String(sourceId ?? '').trim();
        if (!/^\d+$/.test(productId) || (typeof sourceId === 'number' && !Number.isSafeInteger(sourceId)) ||
            (g.nm_id != null && String(g.nm_id) !== productId)) fail('WB 商品编号无效或不一致。');
        const representative = productId === repId;
        if (representative) representatives++;
        const read = (key, detail) => representative && cell(key) != null && cell(key) !== '' ? cell(key) : detail;
        const images = TableParser.buildGallery(read('imageUrl', ''), g.images, '');
        const sourcePrice = this.number(read('price', g.price));
        const sizeRows = Array.isArray(g.sizes_table) ? g.sizes_table : [];
        products.push({
          rowIndex: r + 1, productId, representative, source: 'wb',
          vendorCode: representative ? String(cell('vendorCode') || '').trim() : '',
          unsafeProductId: representative && [row[idCol], cell('vendorCode')].some(value =>
            typeof value === 'number' && (!Number.isSafeInteger(value) || String(value).length > 15)),
          categoryCn: String(cell('categoryCn') || ''), subjectId: Number(g.subject_id), subjectRootId: Number(g.subject_root_id),
          nameRu: String(read('nameRu', g.name) || '').trim(), nameCn: String(read('nameCn', '') || ''),
          description: String(g.description || ''), brand: String(read('brand', g.brand_name) || ''),
          imageUrl: images[0] || '', primaryImage: images[0] || '', imagesAll: images,
          productUrl: String(read('productUrl', g.goods_source_url) || ''), videoUrl: String(g.video || ''),
          price: sourcePrice, sizes: sizeRows.map(s => ({
            techSize: String(s.techSize ?? '0'), wbSize: String(s.wbSize ?? ''), price: this.number(s.price)
          })),
          options: Array.isArray(g.options) ? g.options : [],
          // The shared listing builder expects millimetres and grams.
          packLength: this.number(read('packLength', g.dimensions?.length)) * 10,
          packWidth: this.number(read('packWidth', g.dimensions?.width)) * 10,
          packHeight: this.number(read('packHeight', g.dimensions?.height)) * 10,
          packWeight: this.number(read('packWeight', g.weight)) * 1000,
          rating: TableParser.num(cell('rating')), monthSales: TableParser.num(cell('monthSales')),
          returnRate: TableParser.num(cell('returnRate')), dealRate: TableParser.num(cell('dealRate'))
        });
      }
      if (representatives !== 1) fail('商品ID 必须对应明细中的一个代表商品。');
      missingSkus += Array.isArray(data.missing_sku_ids) ? data.missing_sku_ids.length : 0;
      rowCount++;
    }
    if (!products.length) throw new Error('WB 采集表中没有商品明细。');
    return { source: 'wb', headers, colMap, products, totalRows: rowCount, missingSkus };
  }
};
