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

> 密钥、密码哈希、TLS 证书与 SQLite 数据库均不提交到 Git，仅存放在本机 `/etc/vps-monitor` 与 `/var/lib/vps-monitor`。

```bash
# 1. 在 Nuyek 拉取最新仓库（不修改现有项目）
cd /root/bot-fleet && git pull

# 2. 创建专用非 root 服务端用户与目录
useradd --system --no-create-home --shell /usr/sbin/nologin vpsmon || true
mkdir -p /opt/vps-monitor /etc/vps-monitor /var/lib/vps-monitor
cp -r /root/bot-fleet/vps-monitor/server /opt/vps-monitor/server
chown -R root:root /opt/vps-monitor/server
chown -R vpsmon:vpsmon /var/lib/vps-monitor
chmod 0700 /var/lib/vps-monitor

# 3. 准备 TLS 证书（二选一：正式域名 Let's Encrypt，或私有自签 CA/证书）
# 示例（自签 IP/域名证书，将 server.crt 分发给 Agent 作为 CA_CERT_FILE）：
openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
  -keyout /etc/vps-monitor/server.key \
  -out /etc/vps-monitor/server.crt \
  -subj "/CN=你的Nuyek域名或IP" \
  -addext "subjectAltName=IP:你的Nuyek公网IP"
chown root:vpsmon /etc/vps-monitor/server.key /etc/vps-monitor/server.crt
chmod 0640 /etc/vps-monitor/server.key
chmod 0644 /etc/vps-monitor/server.crt

# 4. 生成管理员密码哈希与 64 位随机 Agent Token
python3 /opt/vps-monitor/server/server.py --hash-password
openssl rand -hex 32

# 5. 基于模板写入未跟踪配置 /etc/vps-monitor/server.env（权限 0640）
cp /root/bot-fleet/vps-monitor/.env.example /etc/vps-monitor/server.env
# 编辑 /etc/vps-monitor/server.env 填入 ADMIN_PASSWORD_HASH、AGENT_TOKEN 与证书路径
chown root:vpsmon /etc/vps-monitor/server.env
chmod 0640 /etc/vps-monitor/server.env

# 6. 注册并启动 systemd 服务（默认监听 https://0.0.0.0:8443）
cp /root/bot-fleet/vps-monitor/server/vps-monitor-server.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now vps-monitor-server.service
systemctl status vps-monitor-server.service --no-pager
```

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
printf '%s\n' '<你的AGENT_TOKEN>' > /etc/vps-monitor-agent/token
chown root:monitor /etc/vps-monitor-agent/token
chmod 0440 /etc/vps-monitor-agent/token
# 若服务端使用自签证书，复制 server.crt 到 /etc/vps-monitor-agent/ca.crt (chmod 0444)

# 4. 写入 agent.env（参考 agent/agent.env.example）
cat > /etc/vps-monitor-agent/agent.env <<'EOF'
SERVER_URL=https://你的Nuyek公网IP或域名:8443/api/v1/ingest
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
