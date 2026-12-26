# 阿里云 ECS（Alibaba Cloud Linux 4）部署指南

部署模板中的 203.0.113.10 和 wb.example.com 为示例，使用前请替换为自己的服务器地址及域名。

---

## 第一步：阿里云控制台安全组放行端口

在浏览器阿里云 ECS 控制台 → 左侧 **网络与安全 → 安全组 → 管理规则 → 入方向**：
- 放行 **TCP `80`**（HTTP 访问）与 **TCP `443`**（后续绑定域名与 HTTPS 使用）。
- **切勿放行 `18765` 端口到公网**！后端只监听本机 `127.0.0.1:18765`，统一由 Nginx 安全代理。

---

## 第二步：打包上传代码（勿上传本机 `.workbench-data`）

本机 Windows 存有的 `.workbench-data/` 数据库使用的是 Windows DPAPI 加密，直接拷贝到 Linux 无法解密 WB 令牌。请在云端初始化全新库后重新接入店铺：

1. 将整个项目文件夹（排除 `.workbench-data` 与 `__pycache__`）打包为 `wb-desk.zip` 或通过 Git / SCP 上传至服务器 `/opt/wb-desk`。
2. 如侵权回复 PDF 需要固定中俄字体，可同时把 Windows 本机的 `C:\Windows\Fonts\simhei.ttf` 复制到服务器的 `/opt/wb-desk/fonts/simhei.ttf`（只允许 `.ttf` 文件，不放 `.ttc`）。

例如在本机 PowerShell 打包并上传（如果已开通 SSH）：

```powershell
# 1. 在项目根目录执行（跳过 .workbench-data 与 __pycache__）
tar -acf wb-desk.tar.gz --exclude=.workbench-data --exclude=__pycache__ --exclude=.git .
scp wb-desk.tar.gz root@203.0.113.10:/root/
```

---

## 第三步：在服务器一键安装并启动

通过阿里云网页端 **「远程连接」** 或 SSH 登录后执行：

```bash
mkdir -p /opt/wb-desk
tar -xzf /root/wb-desk.tar.gz -C /opt/wb-desk
chmod +x /opt/wb-desk/deploy/setup_linux.sh
bash /opt/wb-desk/deploy/setup_linux.sh
```

脚本会自动执行以下动作：
1. 安装 `python3`、`nginx`、`Pillow` 等基础环境；
2. 运行 [check_cloud_network.py](check_cloud_network.py) 实测 **加密、PDF 字体、WB 各接口出海连通性与飞书连通性**；
3. 注册并启动后台服务 `wb-desk.service`（开机自启 + 崩溃自拉起）；
4. 启动 Nginx 反向代理（默认已开 gzip 压缩，缓解 1 Mbps 带宽传输压力）。

---

## 第四步：第一时间初始化总账户与迁移数据

部署启动后，立刻用浏览器访问：`http://203.0.113.10`

1. 页面会首先弹出 **「初始化总账户」**，请立即设置管理员账号与强密码并登录。
2. 进入 **「子账户与权限」**，为同事创建子账户，勾选对应的功能权限与授权店铺。
3. 进入 **「店铺管理」** 与 **「飞书与定时任务」**，导入店铺 API 令牌并填入飞书 App ID / Secret。
4. 同事浏览器如需使用 **「WB 数字仲裁侵权助手」**：在工作台「侵权投诉」页生成连接令牌，在插件弹窗里把工作台地址改为 `http://203.0.113.10`（或绑定的 HTTPS 域名）即可。

---

## 常用运维命令

```bash
# 查看工作台运行状态与日志
systemctl status wb-desk
journalctl -u wb-desk -n 80 --no-pager

# 重启工作台
systemctl restart wb-desk

# 单独重测服务器到 WB / 飞书网络与字体
python3 -B /opt/wb-desk/deploy/check_cloud_network.py
```

## 关于 10 人团队使用的带宽与安全提示

- 您当前 1 Mbps 固定带宽相当于 **128 KB/s**，10 人并发看评价图或下载 PDF 会较慢；可在阿里云控制台将公网带宽临时改为 **按使用流量计费（峰值 10~20 Mbps）**，只按实际消耗的流量收费，性价比高很多。
- 强烈建议尽快为服务器绑定一个域名并申请免费 Let's Encrypt HTTPS 证书（参考 `deploy/nginx-wb-desk.conf` 注释段），避免同事登录密码与插件令牌在明文 HTTP 下传输。
