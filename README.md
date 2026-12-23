# TeleMemo Hub — 随身便签与周期事件 Telegram 管家

一个**零第三方依赖**（仅需系统自带 Python 3.8+ 与内置 SQLite）、**极易迁移**的私人便签与周期事件提醒网页 + Telegram 机器人系统。

---

## ✨ 核心功能

1. **📝 随身便签 + 自定义唯一 UID**
   - 随时打开网页写下容易忘的账号、密码、配置、地址并保存。
   - 每条便签均可自定义**唯一 UID**（如 `wifi`、`vps1`、`bank`），也支持一键随机生成。
   - **Telegram 秒查**：在 Telegram 中向你的机器人直接发送 `UID`（如发送 `wifi`），机器人立刻把完整便签内容发给你；若记不清完整 UID，支持模糊联想与 `/list` 一键列出所有便签按钮。
   - 支持在 Telegram 直接发送 `/add UID 内容` 快速新建或更新便签。

2. **🔔 周期事件管理 + Telegram 自动提醒**
   - 支持录入**事件名称、目标日期、事件周期、提醒周期、费用（支持多币种汇总）、网址、备注**。
   - **两种灵活提醒模式**：
     - **固定周期提醒**：严格每隔 `N` 分钟 / 小时 / 天 / 周 / 个月自动推送提醒。
     - **到期前提前提醒**：在目标日前提前 `N` 天开始按周期提醒，到期后自动按事件周期顺延至下一期（非常适合 VPS、域名、会员续费、房租账单）。
   - **Telegram 消息交互按钮**：提醒卡片自带 `🌐 打开事件网址`、`✅ 本期已办/顺延下期`、`💤 3小时后再提醒` 快捷按钮。

3. **💰 存款金库（全方位攒钱与资产管理）**
   - **多账户/多币种看板**：支持按银行定期、活期余额宝、理财基金、外币/USDT、公积金等分账户记录，支持主折算币种与自定义汇率、一键隐私隐藏金额（`****`）、被动年化利息测算、资金结构占比条。
   - **存取/校准/互转全流水**：支持 `➕ 存入攒钱`、`➖ 支取动用`、`⚖️ 直接校准最新余额` 以及 `🔄 账户间资金互转`（活期转定期不虚增月度收支），自动绘制**近 6 个月净攒钱趋势图**；定期存款支持一键生成 Telegram 到期提醒事件。
   - **🎯 攒钱目标与心愿单**：目标进度可**自动联动全部总存款**或绑定指定专户，设定截止日期后自动计算剩余每月/每日需存金额。
   - **Telegram 随时查账与记账**：发送 `/money` 查看总存款与目标进度条；发送 `/save +2000 发工资` 或 `/save -300 消费`（可用 `@账户名` 指定账户）一句话完成记账。

4. **🛡️ 隐私与安全保护**
   - **机器人身份锁定**：仅响应你绑定的 `TELEGRAM_CHAT_ID`，陌生人发任何消息均被拦截。
   - **可选网页访问密码**：公网部署可随时在「迁移与设置」中开启访问密码，手机/电脑登录一次后自动保持会话。
   - **GitHub 安全隔离**：`.gitignore` 已自动排除 `.env` 密钥与 `data/` 数据库，直接上传 GitHub 不会泄露 Token 或私人便签。

---

## 🚀 快速启动

### 本地 Windows 启动
双击运行 `start.bat`，或执行：
```powershell
python app.py
```
浏览器打开：`http://127.0.0.1:8080`

### Linux 服务器一键部署（推荐，自动注册开机自启）
```bash
git clone <你的GitHub仓库地址> telememo
cd telememo

# 方式 A：一行命令免交互部署
TELEGRAM_BOT_TOKEN="你的BotToken" TELEGRAM_CHAT_ID="你的账号ID" bash deploy.sh

# 方式 B：交互式引导部署
bash deploy.sh
```

### Docker Compose 一键部署
```bash
cp .env.example .env
# 编辑 .env 填入 TELEGRAM_BOT_TOKEN 和 TELEGRAM_CHAT_ID
docker compose up -d --build
```

---

## 📦 换服务器一键替换指南（3 种零损方案任选）

### 方案 1：Telegram 聊天窗零文件传输恢复（最省心！）
1. 在旧服务器上，向 Telegram 机器人发送 `/backup`（或在网页「迁移与设置」点击 **一键发送备份到 Telegram**），机器人会把最新 `.json` 备份文件发到你的聊天窗。
2. 在新服务器上执行上面的一键部署命令启动服务。
3. 在 Telegram 聊天窗里，直接把刚才那个 `.json` 备份文件**转发/发送给机器人**（可附言 `/restore`），新服务器**瞬间完成全量数据替换**！

### 方案 2：网页端一键导出 / 导入替换
1. 旧网页打开「🚀 迁移与设置」→ 点击 **📥 下载备份数据包 (.json)**（勾选“同时打包机器人配置”）。
2. 新服务器部署后打开网页 →「🚀 迁移与设置」→ 选择该 JSON 文件点击 **📤 立即导入恢复** 即可一键替换所有便签、事件与配置。

### 方案 3：命令行一键部署并同时替换备份
```bash
bash deploy.sh --restore ./tele-memo-backup.json
```

---

## 🤖 Telegram 机器人常用指令

| 发送内容 | 功能说明 |
| :--- | :--- |
| `<任意UID>`（如 `wifi`） | 立即返回对应 UID 的便签标题与完整内容 |
| `/list` | 查看所有便签 UID 目录（附带一键点击查看按钮） |
| `/events` | 查看所有周期事件、费用及下次提醒时间 |
| `/money` | 查看总存款净值、各账户明细与攒钱目标进度条 |
| `/save <+存入/-支取/=校准> [备注] [@账户名]` | 在聊天窗一句话快捷记账（如 `/save +3000 @招行定期 发工资`） |
| `/add <UID> <内容>` | 在聊天窗快速新建或覆盖更新一条便签 |
| `/backup` | 立即生成并发送最新 `.json` 完整备份文件到聊天窗 |
| 发送 `.json` 备份文件 | 自动一键替换恢复全部便签与事件数据 |
| `/help` | 查看指令帮助 |

---

## 🛡️ 多机器人内核级沙箱隔离部署 (`fleet.sh`) + NodeSeek 双向传话机器人

针对 **512MB 内存 / 5GB 硬盘** 等轻量 VPS（如 Evoxt `VM-0.5`），本项目提供比 Docker 更轻量且同等级内核隔离的 **`fleet.sh`** 编排器：
- **零守护进程开销**：避免 Docker 引擎占用 ~130MB 内存与 ~1.5GB 镜像空间，单机器人仅占 ~18MB 内存，512MB 小鸡可轻松隔离运行 10+ 个机器人。
- **Linux 内核级隔离**：每个机器人分配独立系统用户 `bot_<名称>`、`ProtectSystem=strict` 全盘只读、`ProtectHome=yes` 隐藏 `/root`、专属 `0700` 数据沙箱 `/var/lib/bot-fleet/<名称>` 以及 Cgroups v2 内存上限硬锁。

### 一键部署多个隔离机器人
```bash
# 1. 初始化主机底座（自动配置 512MB Swap 与 40MB 系统日志上限）
bash fleet.sh init

# 2. 在独立沙箱 bot_memorobot 中部署 MemoRobot
TELEGRAM_BOT_TOKEN="你的MemoToken" TELEGRAM_CHAT_ID="你的账号ID" WEB_PASSWORD="网页密码" bash fleet.sh deploy memorobot

# 3. 在独立沙箱 bot_nodeseek 中部署 NodeSeek 简介双向传话机器人
RELAY_BOT_TOKEN="在BotFather新建的传话BotToken" OWNER_CHAT_ID="你的账号ID" bash fleet.sh deploy nodeseek

# 4. 在独立沙箱 bot_vpsprobe 中部署 TeleProbe 多 VPS 探针监控墙 + 异常告警机器人 (默认端口 8081)
PROBE_BOT_TOKEN="在BotFather新建的探针BotToken" OWNER_CHAT_ID="你的账号ID" ADMIN_PASSWORD="管理密码" bash fleet.sh deploy vpsprobe

# 5. 查看服务器内存/磁盘余量与所有隔离机器人状态
bash fleet.sh status

# 6. 后续接入更多任意 Python 机器人到独立沙箱
bash fleet.sh create mybot4 /path/to/mybot4 bot.py
```

### 🖥️ TeleProbe 多 VPS 探针监控墙 + 异常告警机器人 (`vps_probe/`)
- **极低资源占用**：主控端仅占 ~22MB 内存，被控小鸡 Agent 零依赖且仅占 **< 8MB 内存**。
- **双模式监控**：
  1. **Agent 深度探针**：在面板点击「📋 安装探针」复制一行 `curl ... | bash` 到任意 Linux 小鸡即可上报 CPU、内存、Swap、硬盘、实时上下行网速、月度累计流量及在线时长（本机默认自动监控无需安装）。
  2. **免安装 TCP / HTTP 主动拨测**：填目标 IP+端口（如 SSH `22`）或网址即可监控存活与毫秒级延迟。
- **智能防抖 Telegram 告警**：支持节点离线、恢复在线（附带总断线时长）、CPU 持续高负载、内存不足、硬盘告警、**月度流量超额预警**；支持在网页或发 `/mute 30` 一键开启维护静默，发 `/status` 随时查看所有小鸡卡片。

### 📡 NodeSeek 双向传话机器人 (`nodeseek_relay/bot.py`) 特性与指令
- **推荐挂在 NodeSeek 签名档的链接**：`https://t.me/<你的传话bot用户名>?start=nodeseek`（自动标记 `#nodeseek` 访客来源）。
- **首次算术按钮人机验证**：彻底拦截全网扫号广告 Bot，真人点一下永久放行（可发 `/verify off` 关闭）。
- **无视隐私限制 100% 可靠回信**：支持文字、截图图片、文件、贴纸、语音双向转发；主人**长按引用回复**即可回信，也可点击卡片下方 `💬 连聊` 开启免引用连续对话（发 `/unlock` 退出）。
- **常用主人指令**：`/stats`（访客统计）、`/welcome 新欢迎语`、`/dnd 离线自动回复`（`/dnd off` 关闭）、引用发 `/ban` 拉黑、`/unban ID`、`/blocklist`、`/kwadd 关键词 自动答复`、`/backup` 一键备份。
