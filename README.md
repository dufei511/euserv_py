# 🐔 EUSERV 德鸡自动续期脚本

[![](https://img.shields.io/badge/Language-Python-blue.svg)](https://www.python.org/)
[![](https://img.shields.io/badge/Deployment-GitHub_Actions-orange.svg)]()
[![](https://img.shields.io/badge/Deployment-VPS-green.svg)]()

由于 EUserv 免费主机需要每月手动续期，本项目旨在实现**全自动续期**，支持 GitHub Actions 定时任务或 VPS 本地（独立 `.venv`）/ Docker 部署。

---

## ✨ 主要功能

* **全自动续期与双重核验**：每天自动登录并按德国柏林时区精准判断机器是否到达可续期日期；到期提交续期后，**优先只读轮询 EUserv 续期确认邮件**（`mark_seen=False`，不改动未读状态），超时或未收到时再自动回退至面板 `&action=showorders` 订单列表复核，避免误报。
* **多视图 OCR 识别**：内置基于 `ddddocr` 的多视图色域分离预处理与投票共识机制，提高登录图形验证码识别准确率。
* **AIA 中间证书自动补全**：针对 EUserv 服务端偶发漏发中间证书导致的 SSL 校验失败，自动通过 AIA 补全证书链并保持严格 TLS 校验。
* **多账号并发支持**：支持配置多个账号并行续期，内置收件箱互斥锁与邮件 UID 去重，支持多账号共用同一个转发收件箱。
* **信任设备持久化与日志脱敏**：自动缓存信任设备 Cookie（有效期内跳过登录 PIN 验证），并对日志中的邮箱与 PIN 码进行脱敏处理。
* **异常提醒与续期反馈**：登录异常、获取列表失败或执行续期操作时，自动通过 Telegram / Bark 推送通知（支持超长消息自动分段）。
* **域名邮箱适配**：支持登录邮箱与接收 PIN 码邮箱不一致的场景，支持常见邮箱自动推断 IMAP 地址及手动覆盖。

---

## 🚀 部署方式

### 方案 A：GitHub Actions 部署（推荐）

1. **Fork 本仓库**：点击右上角 `Fork` 按钮到你的账户下。
2. **配置 Secrets**：进入 `Settings` -> `Secrets and variables` -> `Actions`，点击 `New repository secret` 添加下方表格中的变量（工作流已内置 `contents: write` 权限，无需手动修改权限设置）。

### 方案 B：VPS 虚拟主机部署
* 详情请参阅：[VPS 部署指南](./README_VPS.md)。

---

## ⚙️ 配置变量 (Secrets / 环境变量)

| 变量名称 | 是否必须 | 描述 |
| :--- | :---: | :--- |
| `EUSERV_EMAIL` | **是** | EUserv 登录邮箱。多账号请配置 `EUSERV_EMAIL2`、`EUSERV_EMAIL3` 等（GitHub Actions 预设映射至 10，VPS 无上限）。 |
| `EUSERV_PASSWORD` | **是** | EUserv 登录密码。多账号请配置 `EUSERV_PASSWORD2` 等。 |
| `EMAIL_PIN` | 否 | 接收 PIN 码与确认邮件的邮箱（未配置时默认使用登录邮箱）。多账号配置 `EMAIL_PIN2` 等。 |
| `EMAIL_PASS` | 推荐（遇 PIN/邮件核验必填） | 接收 PIN 邮箱的 IMAP 授权码 / **应用专用密码**（Gmail、QQ、163 等邮箱不可直接填登录密码；仅当未配置时才回退使用 `EUSERV_PASSWORD`）。多账号配置 `EMAIL_PASS2` 等。 |
| `IMAP_SERVER` | 否 | 自定义 IMAP 服务器地址（未配置时根据收件邮箱域名自动推断）。多账号配置 `IMAP_SERVER2` 等。 |
| `TG_BOT_TOKEN` | 否 | Telegram Bot Token。 |
| `TG_CHAT_ID` | 否 | Telegram 用户或群组 Chat ID。 |
| `BARK_URL` | 否 | iOS Bark 推送地址，例如：`https://api.day.app/your_key/`。 |
| `MAX_WORKERS` | 否 | 多账号最大并发线程数，默认 `3`。 |
| `MAX_LOGIN_RETRIES` | 否 | 单账号最大登录重试次数，默认 `5`（密码错误或账号锁定时会自动终止重试）。 |
| `UPDATE_INFO_DAYS` | 否 | 每月自动确认保存客户资料的日期（柏林时区，逗号分隔），默认 `2,22`。 |
| `EUSERV_ENV_FILE` | 否 | 显式指定 `.env` 配置文件路径（未设置时默认依次检测当前目录的 `dev.env` 与 `config.env`；不会覆盖已有环境变量且禁用 `$` 插值）。 |

---

## 📬 常见邮箱 IMAP 授权码 / 应用专用密码说明

* **Gmail**：先在 Google 账号安全设置中开启「两步验证」，然后前往 [应用专用密码页面](https://myaccount.google.com/apppasswords) 生成 16 位密码（去掉中间空格后填入 `EMAIL_PASS`）。
  * 应用专用密码仅在创建弹窗时显示一次，建议为 GitHub Actions 与本地调试分别创建独立密码，互不影响。
* **QQ 邮箱 / 163 邮箱**：在网页端「设置 -> 账户 / POP3/SMTP/IMAP」中开启 IMAP 服务，并生成对应的授权码填入 `EMAIL_PASS`。

---

## 📅 运行说明

1. **首次运行**：配置完成后，务必手动在 `Actions` 页面执行一次工作流以激活定时任务并缓存信任设备 Cookie。
2. **自动执行**：工作流默认每天 **北京时间 20:37** 触发，并在每月 1 号与 15 号自动执行空提交保活（GitHub 官方定时队列拥堵时可能延迟数小时，属正常现象）。
3. **本地调试运行**：

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
# 在当前目录创建 dev.env 填入上述环境变量后运行：
python euser_renew.py
```
