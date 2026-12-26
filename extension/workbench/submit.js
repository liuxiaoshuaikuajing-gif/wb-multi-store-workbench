async function wbSubmit(msg, sender) {
  const {goods, shopId, warehouseId, stock} = msg;
  const vendor = goods?.offer_id;
  if (typeof vendor !== 'string' || !vendor.trim() || vendor.length > 50 ||
      !Number.isSafeInteger(warehouseId) || warehouseId <= 0 ||
      !Number.isSafeInteger(stock) || stock <= 0) throw new Error('仓库、货号或库存无效。');
  const {offer_id, currency_code, formData, sizes_table, primary_image, images, video, options} = goods;
  const product = {offer_id, currency_code, formData, sizes_table, primary_image, images, video, options};
  const result = await WBDesk.fromPopup({method:'publish', goods:product, shopId, warehouseId, stock}, sender);
  if (!['accepted','skip','review'].includes(result?.kind)) {
    throw new WBDesk.BatchPause('工作台未返回有效回执。请在目标店铺查看上架记录。', false, true);
  }
  return result;
}
