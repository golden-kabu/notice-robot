# VPS Monitor — 极简安全优先的多 VPS 只读推送监控系统

零第三方依赖（纯 Python 3 标准库 + 单文件 SQLite + 无构建原生 HTML/CSS/JS），将安全性置于一切功能之上。

## 核心安全架构

1. **零入站端口（被监控 VPS）**：Agent 绝不监听任何端口，不内置任何 HTTP/SSH/调试服务；不采用拉取模型。
2. **严格只读 & 零子进程**：Agent 仅以只读方式打开 `/proc/stat`、`/proc/meminfo`、`/proc/net/dev`、`/proc/uptime`、`/proc/sys/kernel/hostname` 与自身只读配置/Token/CA 证书文件，并通过标准库只读 `os.statvfs` 获取磁盘容量；不写任何文件、不执行任何外部命令或 Shell、无抓包或流量工具调用。
3. **非 root 强制运行**：Agent 启动时主动检测 `os.geteuid() == 0` 并直接拒绝退出；配套 `systemd` 单元以专用无登录用户 `monitor` 运行，启用 `ProtectSystem=strict`、`ReadOnlyPaths=/`、`CapabilityBoundingSet=` 全权限剥离。
4. **严格单向加密通道**：Agent 拒绝非 `https://` 地址，强制校验 TLS 1.2+ 证书；Server 拒绝明文 HTTP，`/api/v1/ingest` 仅返回 `HTTP 204 No Content`（零字节响应体），不存在任何服务端到 Agent 的控制或元数据下发路径。
5. **面板最小权限认证**：单一管理员账号 + `PBKDF2-HMAC-SHA256`（200,000 次迭代）密码哈希 + 单 IP 5 次失败锁 15 分钟 + `HttpOnly; Secure; SameSite=Strict` 会话 Cookie + 每会话独立 `X-CSRF-Token` 校验；所有备注、月配额、周期累计流量与主题颜色均仅保存在服务端单文件 SQLite。
6. **前端完全自包含**：零外部 CDN、远程字体、远程图标或远程图片；默认采用泛金属光泽的纯黄金色主题（通过 CSS 变量集中管理，管理员可在面板自定义）。

---

## 一、服务端部署（Nuyek `/root/bot-fleet/vps-monitor`）

> - **现有 `8080` 服务完全不动**：本服务默认使用 **`8443`**（且代码层禁止监听 `8080`），不得修改、占用、反代或重启现有 `8080` 服务，新增 `8443` 防火墙规则不得影响 `8080`。
> - **密钥与配置不入库**：密码哈希、Agent Token、`ADMIN_ALLOWED_IPS`、TLS 证书与 SQLite 数据库仅存放在本机 `/etc/vps-monitor` 与 `/var/lib/vps-monitor`，不得写入 Git。
> - **管理面默认仅允许本机回环**：除精确路径 `POST /api/v1/ingest`（仍强制 TLS + `X-Agent-Token`）外，管理面板、静态文件、登录与所有管理 API 在 `ADMIN_ALLOWED_IPS` 留空时**默认仅允许 `127.0.0.1` 与 `::1`**，拒绝所有公网直连与携带代理头的本机绕过请求。

```bash
# 1. 在服务器拉取最新仓库（不修改现有项目）
cd /root/bot-fleet && git pull

# 2. 创建专用非 root 服务端用户与目录
useradd --system --no-create-home --shell /usr/sbin/nologin vpsmon || true
mkdir -p /opt/vps-monitor /etc/vps-monitor /var/lib/vps-monitor
cp -r /root/bot-fleet/vps-monitor/server /opt/vps-monitor/server
chown -R root:root /opt/vps-monitor/server
chown -R vpsmon:vpsmon /var/lib/vps-monitor
chmod 0700 /var/lib/vps-monitor

# 3. 准备 TLS 证书（强制 TLS 1.2+，绝不为消除浏览器自签警告而改明文 HTTP）
# 示例（自签 IP/域名证书，将 server.crt 分发给 Agent 作为 CA_CERT_FILE）：
openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
  -keyout /etc/vps-monitor/server.key \
  -out /etc/vps-monitor/server.crt \
  -subj "/CN=<SERVER_DOMAIN_OR_IP>" \
  -addext "subjectAltName=IP:<SERVER_PUBLIC_IP>"
chown root:vpsmon /etc/vps-monitor/server.key /etc/vps-monitor/server.crt
chmod 0640 /etc/vps-monitor/server.key
chmod 0644 /etc/vps-monitor/server.crt

# 4. 生成管理员密码哈希与 64 位随机 Agent Token
python3 /opt/vps-monitor/server/server.py --hash-password
openssl rand -hex 32

# 5. 基于模板写入未跟踪配置 /etc/vps-monitor/server.env（权限 0640）
cp /root/bot-fleet/vps-monitor/.env.example /etc/vps-monitor/server.env
# 编辑 /etc/vps-monitor/server.env 填入 ADMIN_PASSWORD_HASH、AGENT_TOKEN 与证书路径
# 保守默认保持 ADMIN_ALLOWED_IPS= 留空（仅允许 127.0.0.1 / ::1）且 TRUST_LOCAL_TLS_PROXY=0
chown root:vpsmon /etc/vps-monitor/server.env
chmod 0640 /etc/vps-monitor/server.env

# 6. 注册并启动 systemd 服务（非 root 用户 vpsmon，默认监听 https://0.0.0.0:8443）
cp /root/bot-fleet/vps-monitor/server/vps-monitor-server.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now vps-monitor-server.service
systemctl status vps-monitor-server.service --no-pager
```

### 管理面板访问方式（推荐最佳安全方案：SSH 隧道 + 防火墙仅放行 Agent IP）

1. **方式 A（推荐默认）：SSH 隧道本地访问 + 防火墙仅对被监控 VPS 放行 `8443/tcp`**
   - 保持 `ADMIN_ALLOWED_IPS=` 留空（管理面仅放行 `127.0.0.1` / `::1`）且 `TRUST_LOCAL_TLS_PROXY=0`。
   - 在 Nuyek 防火墙 / 云安全组中，对 `8443/tcp` **仅放行各被监控 VPS（Agent）的公网 IP**（绝不对 `0.0.0.0/0` 开放，也不改动现有 `8080`/`8081` 规则），使 `8443` 对公网扫描器完全不可见。
   - 在本机终端建立 SSH 加密隧道：
     ```bash
     ssh -N -L 8443:127.0.0.1:8443 <SSH_USER>@<SERVER_PUBLIC_IP>
     ```
   - 本地浏览器访问 `https://127.0.0.1:8443` 即可管理。

2. **方式 B（确需固定公网 IP 直连）：`ADMIN_ALLOWED_IPS` + 防火墙双层收口**
   - 在 `/etc/vps-monitor/server.env` 中显式填写精确单 IP（支持逗号分隔 IPv4/IPv6，不接受 CIDR、通配符或 `0.0.0.0`）：
     ```env
     ADMIN_ALLOWED_IPS=127.0.0.1,::1,<ADMIN_PUBLIC_IP>
     ```
   - 同时在服务器防火墙 / 云安全组中**仅放行 `<ADMIN_PUBLIC_IP>` 与各被监控 Agent IP 访问 `8443/tcp`**，不得默认向 `0.0.0.0/0` 放开管理面，也不得为消除证书提示降级为 HTTP。

3. **后续购买域名并启用正式 HTTPS 证书的推荐路径**
   - **优先方案（零反代、最简攻击面）**：使用 `certbot` / `acme.sh` 签发域名证书后直接配置到 `/etc/vps-monitor/server.crt` 与 `server.key`（继续保持 `TRUST_LOCAL_TLS_PROXY=0` 与 SSH 隧道 / VPN 管理访问）。
   - **同机共享 `443` 反代方案（Caddy / Nginx）**：绑定域名后**依然必须保留管理面 `ADMIN_ALLOWED_IPS` 白名单或 VPN / SSH 隧道**；反代后端优先走 TLS（`https://127.0.0.1:8443`，保持 `TLS_CERT_FILE`/`TLS_KEY_FILE` 开启并配置 `TRUST_LOCAL_TLS_PROXY=1` + 精确 `ADMIN_ALLOWED_IPS`），此时服务端仅信任来自本机回环的代理且按从右向左解析首个非回环客户端 IP 进行白名单校验；**绝不让 `server.py` 接受来自公网的明文后端请求**。

---

## 二、Agent 部署（各被监控 Linux VPS）

```bash
# 1. 创建专用非 root 用户 monitor
useradd --system --no-create-home --shell /usr/sbin/nologin monitor || true
mkdir -p /opt/vps-monitor-agent /etc/vps-monitor-agent

# 2. 放入 agent.py（只读）
cp agent/agent.py /opt/vps-monitor-agent/agent.py
chown root:root /opt/vps-monitor-agent/agent.py
chmod 0555 /opt/vps-monitor-agent/agent.py

# 3. 写入只读 Token 与（若用自签证书）CA 证书
printf '%s\n' '<AGENT_TOKEN>' > /etc/vps-monitor-agent/token
chown root:monitor /etc/vps-monitor-agent/token
chmod 0440 /etc/vps-monitor-agent/token
# 若服务端使用自签证书，复制 server.crt 到 /etc/vps-monitor-agent/ca.crt (chmod 0444)

# 4. 写入 agent.env（参考 agent/agent.env.example）
cat > /etc/vps-monitor-agent/agent.env <<'EOF'
SERVER_URL=https://<SERVER_DOMAIN_OR_IP>:8443/api/v1/ingest
NODE_ID=vps-node-01
TOKEN_FILE=/etc/vps-monitor-agent/token
CA_CERT_FILE=/etc/vps-monitor-agent/ca.crt
PUSH_INTERVAL_SEC=30
DISK_MOUNT=/
EOF
chown root:monitor /etc/vps-monitor-agent/agent.env
chmod 0440 /etc/vps-monitor-agent/agent.env

# 5. 注册并启动只读沙箱 systemd 服务
cp agent/vps-monitor-agent.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now vps-monitor-agent.service
```

---

## 三、9 项安全验收自检命令

```bash
# 验收 1：确认被监控 VPS 上 Agent 零监听端口
ss -tulpn | grep -iE "agent|monitor" || echo "OK: 零监听端口"

# 验收 2 & 7：确认 Agent 源码无外部命令/Shell/抓包工具调用
grep -iEn "exec|shell|subprocess|child_process|popen|vnstat|iftop|tcpdump|nethogs" agent/agent.py || echo "OK: 源码洁净"

# 验收 4：确认 Agent 以非 root UID (monitor) 运行
ps -eo user,uid,pid,args | grep "[a]gent.py"

# 本地运行全自动安全与功能测试套件
python3 tests/test_security.py
```
