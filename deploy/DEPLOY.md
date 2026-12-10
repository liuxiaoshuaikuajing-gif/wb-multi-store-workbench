# Linux 服务器（Nginx + systemd）部署指南

本指南适用于常见 Linux 发行版（如 Rocky / CentOS / RHEL / Ubuntu 等，示例服务器公网 IP 使用 RFC 5737 文档占位地址 `203.0.113.10`，示例域名为 `wb.example.com`）。部署时请替换为你的实际服务器地址与域名。

---

## 第一步：配置防火墙 / 云安全组端口

在云主机安全组或防火墙的入方向规则中：
- 放行 **TCP `80`**（HTTP 访问）与 **TCP `443`**（推荐配置 HTTPS）。
- **切勿放行 `18765` 端口到公网**！后端默认只监听本机 `127.0.0.1:18765`，统一由 Nginx 反向代理对外提供服务。

---

## 第二步：上传代码（勿上传本机 `.workbench-data`）

Windows 环境生成的 `.workbench-data/` 数据库默认采用 Windows DPAPI 加密，直接拷贝到 Linux 无法解密已有令牌。请在服务器初始化全新数据目录并在 Web 界面重新接入店铺：

1. 通过 `git clone` 获取源码至 `/opt/wb-desk`，或打包上传（务必排除 `.workbench-data`、`__pycache__` 与 `.git`）。
2. 如侵权回复 PDF 需要固定中俄双语字体，可将支持中俄字符的 TrueType 字体文件（`.ttf`，不支持 `.ttc`）放入 `/opt/wb-desk/fonts/`，或通过环境变量 `WB_PDF_FONT` 指定字体路径。

例如通过压缩包上传：

```bash
# 在项目根目录打包（跳过本地数据与缓存）
tar -czf wb-desk.tar.gz --exclude=.workbench-data --exclude=__pycache__ --exclude=.git .
scp wb-desk.tar.gz root@203.0.113.10:/root/
```

---

## 第三步：在服务器安装并启动

SSH 登录服务器后执行（`setup_linux.sh` 基于 `dnf` 包管理器，Debian/Ubuntu 系统请改用 `apt` 安装 `python3`、`python3-pip`、`nginx`、`fontconfig` 后参考脚本步骤执行）：

```bash
mkdir -p /opt/wb-desk
tar -xzf /root/wb-desk.tar.gz -C /opt/wb-desk
chmod +x /opt/wb-desk/deploy/setup_linux.sh
bash /opt/wb-desk/deploy/setup_linux.sh
```

安装脚本会自动完成以下工作：
1. 安装 `python3`、`nginx` 与基础字体，并尝试安装可选库 `Pillow`、`fonttools`；
2. 运行 [check_cloud_network.py](check_cloud_network.py) 检查跨平台加密、PDF 字体、Wildberries 各接口及飞书开放平台连通性；
3. 注册并启动后台服务 `wb-desk.service`（开机自启 + 异常自动拉起）；
4. 配置并启动 Nginx 反向代理（默认开启 gzip 压缩以提升多人并发访问体验）。

> **提示**：如希望固定域名或 IP 白名单，可在 `/etc/systemd/system/wb-desk.service` 中取消注释并设置 `WB_ALLOWED_HOSTS=wb.example.com,203.0.113.10`，以及按需配置 `WB_MASTER_KEY`（用于保护服务器上的 API 凭据密文）。修改后执行 `systemctl daemon-reload && systemctl restart wb-desk`。

---

## 第四步：初始化总账户与配置店铺

服务启动后，在浏览器访问：`https://wb.example.com`（或 `http://203.0.113.10`）：

1. 首次访问会提示 **「初始化总账户」**，请立即设置管理员用户名与强密码并登录。
2. 进入 **「子账户与权限」**，按需为团队成员创建子账户，并分配功能权限与授权店铺。
3. 进入 **「店铺管理」** 与 **「飞书与定时任务」**，录入 WB API 令牌、飞书 App ID / App Secret 及目标飞书表格链接。
4. 如需在浏览器中使用 **「WB 数字仲裁侵权助手」**（`arbitration-extension/`）：在工作台「侵权投诉」页生成连接令牌，在插件弹窗里将工作台地址设置为 `https://wb.example.com`（或 `http://203.0.113.10`）即可。

---

## 常用运维命令

```bash
# 查看工作台运行状态与最近日志
systemctl status wb-desk
journalctl -u wb-desk -n 80 --no-pager

# 重启工作台
systemctl restart wb-desk

# 单独重测服务器到 WB / 飞书网络与 PDF 字体
python3 -B /opt/wb-desk/deploy/check_cloud_network.py
```

## 安全与运维建议

- **启用 HTTPS**：强烈建议绑定域名并配置免费 Let's Encrypt 证书（参考 `deploy/nginx-wb-desk.conf` 中的 443 HTTPS 配置块，可使用 `certbot --nginx` 自动签发），避免账号密码与插件令牌在明文 HTTP 下传输。
- **定期加密备份数据**：业务数据位于 `/opt/wb-desk/.workbench-data/workbench.sqlite3`（如未设置 `WB_MASTER_KEY`，Linux 下还会自动生成同目录主密钥文件），请定期加密备份到安全的离线或私有存储。
