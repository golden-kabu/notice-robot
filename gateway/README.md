# Cloudflare Zero-Leak Hardened Gateway (`gateway/`)

通用最高安全隐私反向代理部署器，将 **TeleMemo (`8080`)**、**TeleProbe (`8081`)** 与 **VPS Monitor (`8443`)** 统一收口到同一 Cloudflare 域名下的随机私密子域名中。

## 核心安全防护层
1. **通配符证书防枚举**：仅配置 Cloudflare DNS 通配符 `*`（橙云代理）+ Cloudflare 15 年 Origin CA 通配符证书（`*.<YOUR_DOMAIN>`），真实子域名永远不会出现在公开证书透明度日志（CT Logs）中。
2. **源站 IP 彻底隐身 + 双向 mTLS**：Caddy 仅监听 `443/tcp`（关闭 `80` 端口与 `admin` API），强制校验 Cloudflare Authenticated Origin Pulls 客户端证书；`ufw` 关闭 `80/8080/8081/8443` 对外访问，仅允许 Cloudflare 官方 IPv4/IPv6 回源段访问 `443/tcp`。
3. **三后端全回环锁定**：`TeleMemo` (`127.0.0.1:8080`)、`TeleProbe` (`127.0.0.1:8081`, `PUBLIC_VIEW=0`)、`VPS Monitor` (`https://127.0.0.1:8443` 后端继续走强 TLS)，随时保留 SSH 隧道备用通道。
4. **固定 VPN 出口 IP 白名单**：由 mTLS 验签后的 `CF-Connecting-IP` 校验管理访问来源（支持同时填写多个 IPv4 / IPv6 出口），非白名单一律返回 `403` 空体；根域名与所有未知子域名直接 `abort` 静默丢弃。
5. **Agent 443 推送免自签证书**：远程被监控 VPS 直接向 `https://<MONITOR_SUB>.<YOUR_DOMAIN>/api/v1/ingest` 推送，使用系统公共根证书校验且完全不暴露主控机真实 IP。

## 快速使用（在主控 Linux VPS 上执行）
```bash
cd /root/bot-fleet && bash fleet.sh update
bash /root/bot-fleet/gateway/setup_gateway.sh
```
> 配置文件与证书仅保存在本机 `/etc/caddy/gateway.env`（`0600`）与 `/etc/caddy/certs/`（`0750`），绝不写入 Git 仓库。后续需要增删 VPN 出口 IP 时，直接重新运行 `bash /root/bot-fleet/gateway/setup_gateway.sh` 即可无损更新。
