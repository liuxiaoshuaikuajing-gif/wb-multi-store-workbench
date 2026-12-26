# WB Multi-Store Workbench（Wildberries 多店铺运营工作台）

## 2026-12-26 店铺管理源码备份

本分支保存了截至 12 月 25 日的本地工作台、测试、数字仲裁插件和部署模板。运行前请自行设置飞书表格地址（环境变量 WB_DEFAULT_FEISHU_URL 或工作台设置），并将部署示例和插件中的示例主机名、IP 替换成实际值。店铺数据库、登录凭据、报表和历史部署包均未上传。

本分支沿用原公开仓库的发布范围，保留上架功能的服务端接口。恢复智能上架助手的下载功能时，请将另行备份的 extension 目录放回项目根目录。

面向 Wildberries（中国跨境卖家）的多店铺运营工作台与数字仲裁辅助工具。后端基于 Python 3.8+ 标准库与 SQLite 构建，零必填 Web 框架依赖，配套原生 Web 前端与自研 Chrome/Edge「WB 数字仲裁侵权助手」插件，支持单机本地运行或团队 Linux（Nginx + systemd）多角色协同部署。

## 主要功能模块

- **多店铺与权限管理（`auth.py` / `shared.py`）**
  - 支持接入中国内地（CN）和中国香港（HK）注册的 WB 跨境店铺及沙盒账户，自动解析 JWT 权限范围与有效期；
  - 支持总管理员、代理/分组管理员及子账户细粒度功能权限与店铺范围隔离，全量审计操作日志；
  - 凭据本地加密保存（Windows DPAPI / 跨平台 HMAC + 流加密主密钥）。
- **运营总览与店铺余额（`app.py` / `wb_finance.py`）**
  - 按店铺和代理权限汇总订单与采购成本。具备 WB 财务权限的正式店铺可查看余额、可提现金额及与昨日快照的差额。
- **FBS 订单同步与飞书采购协同（`orders_sync.py` / `orders_feishu.py` / `feishu_order_sort.py`）**
  - 自动拉取多店铺 FBS 订单、订单状态、卖家仓库、核准折后售价与商品主图；
  - 一键/定时导出到飞书电子表格（支持新老店铺分组表与按月分表），定时回读采购成本并按成本占比阈值高亮预警；
  - 支持定时查漏并按下单时间整理整行，保留采购人员填写的列。每日成本拉取可单独设置。
- **在售商品目录与每日分步卖家折扣（`wb_catalog.py` / `discount_daily.py` / `price_review.py`）**
  - 在后台同步商品目录、价格与库存，缓存商品主图和缩略图。兼容自备上架插件的服务端队列可核验商品卡、媒体、价格和库存；
  - 按店铺与卖家货号前缀配置每日定时分步折扣（0–24% 先调至 25% 再调至 49%，25–48% 直达 49%），自动跟踪回执与 WB 价格审查状态。
- **平台促销日历（`wb_promotions.py`）**
  - 同步 WB 促销活动日历与符合条件的商品列表，辅助核价与管理活动参与。
- **客服评价与提问自动回复（`wb_ops.py` / `customer_schedule.py`）**
  - 按店铺维护俄语回复模板，支持提问关键词匹配与评价星级/内容规则，支持定时扫描自动回复与人工兜底处理。
- **侵权投诉与数字仲裁助手（`rights_auto.py` / `wb_pdf.py` / `arbitration-extension/`）**
  - 在工作台或插件中选择店铺，手动录入案件号和涉诉商品编号。提交会清零这些商品的 FBS 库存并移入回收站，请先核对店铺与商品。
  - 可查询处理进度、下载核验 PDF 并自行上传至 WB 原案件。已获授权的案件服务商可按店铺另行接入。

## 目录结构

```text
.
├── app.py                     # HTTP 服务入口、API 路由与静态页面托管
├── auth.py                    # 多角色账号、会话认证与审计日志
├── shared.py                  # SQLite 存储、凭据加密与 WB 通用请求封装
├── orders_sync.py             # FBS 订单拉取、价格核准与本地缓存
├── orders_feishu.py           # 飞书表格导出、主图转码与采购成本回读
├── feishu_order_sort.py       # 飞书采购表行排序和移动结果核对
├── wb_finance.py              # 店铺余额与每日快照
├── wb_catalog.py              # 多店铺在线商品目录与仓库查询
├── catalog_cache.py           # 在售商品本地缓存
├── catalog_sync.py            # 商品目录后台同步与断点续传
├── image_cache.py             # 主图与缩略图缓存
├── direct_listing.py          # 自备上架插件的服务端任务队列
├── discount_daily.py          # 每日分步卖家折扣调度与核验
├── price_review.py            # WB 价格审查（隔离）跟踪
├── wb_promotions.py           # 平台促销活动日历与商品管理
├── wb_ops.py                  # 客服评价/提问、侵权案件与商品下架处置
├── rights_auto.py             # 仲裁案件队列、处理进度与授权渠道回执
├── wb_pdf.py                  # 中俄双语 A4 PDF 生成（原生 TrueType 嵌入）
├── customer_schedule.py       # 评价/提问定时自动回复调度
├── workflow.py                # 后台任务调度与插件会话桥接
├── history.py                 # 历史记录分页与检索辅助
├── web/                       # 原生 HTML / CSS / JS 前端工作台
├── arbitration-extension/     # 自研 Chrome/Edge「WB 数字仲裁侵权助手」插件
├── deploy/                    # Linux (Nginx + systemd) 部署模板与连通性自检脚本
├── Start-Workbench.ps1        # Windows 后台启动脚本
├── 启动工作台.cmd              # Windows 一键启动快捷方式
├── test_*.py                  # 单元测试套件（基于标准库 unittest）
├── .env.example               # 环境变量配置示例
└── requirements.txt           # 可选增强依赖说明
```

## 快速启动

### 1. 环境要求

- **Python 3.8+**（核心功能仅使用标准库，无需安装额外 Web 框架）
- 可选增强依赖（用于飞书图片 WebP→PNG 转码及 Linux 下 PDF 字体子集精简）：

```bash
pip install -r requirements.txt
```

### 2. 本地启动

**Windows**：双击 `启动工作台.cmd`，或在终端运行：

```powershell
python -B app.py
```

**Linux / macOS**：

```bash
python3 -B app.py
```

启动后在浏览器打开 `http://127.0.0.1:18765/`：
1. 在「店铺管理」添加 Wildberries API 令牌；
2. 如需导出采购表，在「飞书与定时任务」配置飞书 App ID / App Secret 与目标表格 URL；
3. 如用于多人访问或云端部署，请先初始化总管理员账号密码。

更多日常操作说明可参阅 [使用说明.md](使用说明.md)。

## 环境变量说明

完整示例见 [.env.example](.env.example)：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `WB_HOST` | `127.0.0.1` | 后端监听地址（Nginx 反代部署建议保持 `127.0.0.1`） |
| `WB_PORT` | `18765` | 后端监听端口（也可通过 `--port` 参数覆盖） |
| `WB_TRUST_PROXY` | `0` | 设为 `1`/`true`/`yes` 启用反向代理信任模式（解析 `X-Forwarded-*` 并禁用本地自动引导登录） |
| `WB_ALLOWED_HOSTS` | 空 | 允许访问的 `Host` 白名单，逗号分隔（如 `wb.example.com,203.0.113.10`） |
| `WB_MASTER_KEY` | 空 | 跨平台凭据加密主密钥；未设置时非 Windows 环境会在数据目录自动生成 `.master.key` |
| `WB_WORKBENCH_DATA` | `./.workbench-data` | SQLite 数据库与运行时文件目录 |
| `WB_WORKBENCH_NO_IMPORT` | `0` | 设为 `1` 跳过首次启动初始化标记逻辑（常用于测试） |
| `WB_DEFAULT_FEISHU_URL` | 空 | 默认飞书电子表格 / 知识库 URL（未在 Web 设置页覆写时生效） |
| `WB_CLAIMS_PROVIDER_KEYS` | 未配置 | 可选的[仲裁渠道配置](arbitration-extension/README.md)，仅在对接授权服务商时设置。手动登记无需配置。 |
| `WB_PDF_FONT` | 空 | 中俄双语 PDF 嵌入字体路径（`.ttf` 单字体文件） |

## 部署指引

### Linux（Nginx + systemd）

项目内置完整的部署脚本与配置模板（位于 `deploy/`）：

- [deploy/DEPLOY.md](deploy/DEPLOY.md)：完整 Linux 部署与 HTTPS 配置步骤
- [deploy/setup_linux.sh](deploy/setup_linux.sh)：依赖安装、网络自检、systemd 与 Nginx 配置脚本
- [deploy/wb-desk.service](deploy/wb-desk.service)：systemd 服务模板
- [deploy/nginx-wb-desk.conf](deploy/nginx-wb-desk.conf)：Nginx HTTP/HTTPS 反向代理模板
- [deploy/check_cloud_network.py](deploy/check_cloud_network.py)：加密、PDF 字体及 WB/飞书接口连通性预检脚本

### Docker（示例参考）

因后端无强制第三方依赖，也可直接基于官方 `python:3.12-slim` 镜像运行，将 `/app/.workbench-data` 挂载为持久化卷，并传入 `WB_HOST=0.0.0.0`、`WB_TRUST_PROXY=1`、`WB_MASTER_KEY` 等环境变量，前方配合 Nginx / Caddy 提供 HTTPS 入口。

## 安装数字仲裁浏览器插件

自研插件位于 `arbitration-extension/`，适用于 Chrome / Edge：

1. 打开 `chrome://extensions/`（或 `edge://extensions/`），开启右上角 **开发者模式**；
2. 点击 **加载已解压的扩展程序**，选择项目中的 `arbitration-extension` 文件夹；
3. 在工作台「侵权投诉」页面生成插件连接令牌（`wba_...`）；
4. 点击浏览器右上角插件图标，填写工作台地址（本地为 `http://127.0.0.1:18765`，云端部署填实际 HTTPS 域名）与连接令牌并保存测试。

详细使用流程见 [arbitration-extension/README.md](arbitration-extension/README.md)。

## 运行测试

在项目根目录执行全量单元测试（全部使用临时目录与模拟接口，不会修改本地生产数据或请求外部网络）：

```bash
python -B -m unittest discover -v
```

缩略图转码测试需要安装 Pillow 或 OpenCV 与 NumPy。另可使用 Node.js 运行仲裁插件的模拟测试。

```bash
node --test arbitration-extension/tests/popup.cjs
```

## 安全与免责声明

- **请妥善保管敏感数据**：`.workbench-data/` 下的 SQLite 数据库、`.master.key` 与 `.env` 文件均包含店铺业务数据或密钥，**切勿提交到任何代码仓库**。
- **合规使用**：本项目为独立开发的开源工具，与 Wildberries 或飞书（Lark）官方无隶属关系；使用前请遵守各平台 API 使用条款与速率限制。
- **关于上架扩展**：本开源仓库仅包含纯自研后端、前端工作台、`arbitration-extension/` 与部署模板，不包含任何第三方浏览器上架插件源码或数据文件。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
