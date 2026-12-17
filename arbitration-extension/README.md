# WB Desk 数字仲裁助手

## 店铺使用说明

1. 在工作台网页「侵权投诉」下载插件并解压。在 Chrome 或 Edge 的扩展管理页打开开发者模式，选择「加载已解压的扩展程序」，指定包含 `manifest.json` 的文件夹。网页「侵权投诉」也提供案件登记及下载入口。
2. 在工作台「侵权投诉」生成插件连接令牌。打开插件填写工作台地址（本地默认 <http://127.0.0.1:18765>，云端请填写自己的 HTTPS 地址，如 https://wb.example.com）和 `wba_` 令牌，点击「保存并测试连接」。
3. 打开 WB 的数字仲裁案件详情，核对所属店铺、案件编号和被投诉商品。在插件中选择该店，粘贴案件编号及全部被投诉商品的 WB 编号。可用换行、空格或逗号分隔，每案支持最多 100 个不同的商品编号。请只填写该店被投诉的商品。
4. 点击「登记并清零库存、移入回收站」即启动处置。工作台按案检查商品，仅对该店所列编号执行 FBS 库存清零、移入回收站和结果回读。该店需具备有效的商品及 FBS 库存写权限。登记成功后可以关闭浏览器弹窗。
5. 弹窗在案件处理期间自动刷新进度。重新打开时，选择同一店铺，填写原案件编号并点击「查看进度」，无需再填写商品编号。网络中断后也先查进度。显示「需核对」时，根据详情或网页「侵权投诉」中的记录处理。
6. 核验完成后点击「下载核验 PDF」。PDF 依据工作台回读的实际结果生成。请到 WB 原案件上传 PDF 并提交回复。上述手动登记流程的处理结果也可在工作台网页查看。

如果已另行接入具备 WB 授权的案件服务商，「侵权投诉」中还可查看相应店铺的案件来源、最近读取时间和服务商处置结果。

## 案件服务商接入

此节供具备 WB 授权数字仲裁业务接口的服务商和工作台运维使用。公开 WB API 的卖家通知提供通知编号、日期、标题及正文。通知本身缺少完整的涉诉商品清单和卖家回复回执，无法作为自动处置依据。可查阅 [WB 卖家通知说明](https://dev.wildberries.ru/en/news/356/wb-api-digest-october-2026) 和 [WB 集成规则](https://dev.wildberries.ru/en/docs/openapi/api-information)。

### 凭据与店铺

每个已获得 WB 案件读写授权的渠道为每个店铺使用独立的高熵令牌。工作台服务进程通过环境变量 `WB_CLAIMS_PROVIDER_KEYS` 读取 JSON 对象，键为工作台店铺 ID，值为令牌 UTF-8 字节的 SHA-256 小写十六进制摘要。可用 Python 标准库 `secrets.token_urlsafe(32)` 生成随机令牌。原始值只应由接入程序作为密钥保管，浏览器弹窗只接受普通工作台插件令牌。

渠道请求使用 HTTPS 及 `Authorization: Bearer <该店渠道令牌>`。POST 请求体为 JSON。先请求 `GET /api/arbitration/status`，读取 `stores[]` 中绑定的 `id`、`sellerSid`、`supplierId`、`enabled`、`providerConfigured`。该令牌只能访问一个店铺。工作台中的连接凭据与 WB 的案件渠道授权分别配置。仅在本店已启用、正式渠道返回的卖家身份与店铺匹配时开始处理。首次绑定时由渠道从 WB 获取精确的卖家身份及商家编号，之后各次相同。

### 读取案件与取得操作许可

渠道按店铺保存列表游标，读取并核实原始案件详情及卖家消息。仅收录被投诉商品，权利人举例或作为比对的商品不能计入。只有完整读取涉诉清单、案件状态和卖家回复后才设置 `complete: true`。分页失败或未知状态留待下一次读取。各店分开调度，按 WB 通道公布的限流等待时间重试读取，批次写入工作台成功后再推进游标，定期重读尚未完成的案件。

`POST /api/arbitration/observe` 的入参示意如下，其中标识符均为示例值。

```json
{
  "store": "wb-example-seller",
  "sellerSid": "example-seller",
  "supplierId": "12345",
  "claim": {
    "id": "100001",
    "supplierId": "12345",
    "state": "pending",
    "nmIds": [123456789, 123456790],
    "complete": true,
    "hasSellerReply": false
  }
}
```

`state` 只取 `pending`、`closed`、`withdrawn`、`answered`、`unknown`。已有卖家回复时如实设置 `hasSellerReply`。每次使用上游刚刚回读的详情，服务端按案件一次推进一个处理阶段。渠道按应答的 `action` 执行。

| action | 渠道操作 |
| --- | --- |
| `wait` | 根据 `phase`、`detail` 及可选的 `retryAt`（Unix 秒）安排下一轮核查。完整核对可能需要多轮；已确认或已跳过的案件结束本轮处理。 |
| `upload` | 本次唯一的上传许可。通过同源 `pdfUrl` 下载，校验 SHA-256 等于 `pdfSha256`，按 `pdfName` 把这份 PDF 上传至同一案件。保存服务商返回的附件标识并回传 `uploaded`。|
| `send` | 本次唯一的回复许可。核实店铺、案件、仍可回复的状态与许可完全一致，在原案使用原样的 `text` 及 `attachmentId` 提交一次。随后回读该案卖家本人发送的回复与附件。 |
| `verify` | 只核对原上传回执或已发表的卖家回复。若无法确定原请求是否成功，保留核验状态并继续回读。 |

`upload`、`send` 按操作分别只发放一次。渠道应在调用上游写接口前持久记录店铺、案件、`attemptId`、操作种类和请求状态。不能通过重新请求许可重放一次结果未知的上传或回复。中断恢复时，先核实上游原始记录。上传成功后，回报附件并用最新案件详情再次调用 `observe`；以新返回的 `send` 许可为准。

### PDF、回执与运行状态

- `GET /api/arbitration/proof?store=…&claimId=…&attemptId=…` 返回本次授权对应的 PDF 字节。使用应答的同源相对路径，在服务端下载并校验摘要。
- `POST /api/arbitration/receipt` 的公共字段为 `store`、`sellerSid`、`supplierId`、`claimId`、`attemptId` 和 `event`。事件 `uploaded` 还需要上游实际返回的 `attachmentId` 及原文件 `pdfSha256`。事件 `confirmed` 还需要相同的附件标识、摘要以及从该案卖家已发表消息回读的 `replyText`。正文与附件须出现在同一条卖家回复中。上传成功或提交按钮返回成功时，案件仍在等待最终回读。
- 对于超时、断线或其他不明确的结果，回报 `event: "uncertain"` 和简短 `detail`。若重新取得原始回执，可用同一个 `attemptId` 补报对应事件。后续读取操作可重试，禁止重放上游写请求。
- `POST /api/arbitration/heartbeat` 接受 `{"store":"wb-example-seller","ok":true,"detail":"本轮成功读取 6 个案件"}`。读取失败时传 `ok: false` 并提供简短原因。该接口更新渠道运行状态。渠道日志及 `detail` 应省略凭据和投诉人个人资料。
