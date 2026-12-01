# 🐔 EUSERV 德鸡自动续期脚本

[![](https://img.shields.io/badge/Language-Python-blue.svg)](https://www.python.org/)
[![](https://img.shields.io/badge/Deployment-GitHub_Actions-orange.svg)]()
[![](https://img.shields.io/badge/Deployment-VPS-green.svg)]()

由于 EUserv 免费主机需要每月手动续期，本项目旨在实现**全自动续期**，支持 GitHub Actions 定时任务或 VPS 本地/Docker 部署。

---

## ✨ 主要功能

* **全自动续期**：每天自动登录并按德国柏林时区精准判断机器是否到达可续期日期，到期自动触发续期并复核结果。
* **多账号并发支持**：支持配置多个账号并行续期，内置收件箱互斥锁与邮件 UID 去重，支持多账号共用同一个转发收件箱。
* **信任设备持久化**：自动缓存信任设备 Cookie，有效期内登录无需重复触发邮件 PIN 验证。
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
| `EMAIL_PIN` | 否 | 接收 PIN 码的邮箱（未配置时默认使用登录邮箱）。多账号配置 `EMAIL_PIN2` 等。 |
| `EMAIL_PASS` | 否 | 接收 PIN 码邮箱的 IMAP 密码或应用专用密码（需开启 IMAP；未配置时默认回退使用 `EUSERV_PASSWORD`）。多账号配置 `EMAIL_PASS2` 等。 |
| `IMAP_SERVER` | 否 | 自定义 IMAP 服务器地址（未配置时根据收件邮箱域名自动推断）。多账号配置 `IMAP_SERVER2` 等。 |
| `TG_BOT_TOKEN` | 否 | Telegram Bot Token。 |
| `TG_CHAT_ID` | 否 | Telegram 用户或群组 Chat ID。 |
| `BARK_URL` | 否 | iOS Bark 推送地址，例如：`https://api.day.app/your_key/`。 |
| `MAX_WORKERS` | 否 | 多账号最大并发线程数，默认 `3`。 |
| `MAX_LOGIN_RETRIES` | 否 | 单账号最大登录重试次数，默认 `5`（密码错误或账号锁定时会自动终止重试）。 |
| `UPDATE_INFO_DAYS` | 否 | 每月自动确认保存客户资料的日期（柏林时区，逗号分隔），默认 `2,22`。 |

---

## 📅 运行说明

1. **首次运行**：配置完成后，务必手动在 `Actions` 页面执行一次工作流以激活定时任务并缓存信任设备 Cookie。
2. **自动执行**：手动执行成功后，系统将按照定时任务每天自动运行，并在每月 1 号与 15 号自动保活工作流。
