# OK-EF Headless 云游戏插件使用指南

本插件以 **零侵入方式** 为 `ok-end-field` 增加 Headless 无头云游戏支持（对接官方网页版《云·终末地》 `https://endfield.hypergryph.com/cloud`），**不修改任何上游文件**，不影响每日自动同步上游 `master`，也不影响原版 `main.py` 桌面端。

## 1. 功能特性

- **全平台无头云游戏**：支持 Linux / Docker 与 Windows 无头运行，兼容 `CloudGameManager` 共享外部 Chromium CDP（`OKEF_CDP_URL` + `OKEF_PROFILE_ROOT`）。
- **1920×1080 高帧率 WebRTC 抓帧**：针对《云·终末地》Welink 视频节点（`#game-video #WelinkGameVideo`）优先检测并过滤静默保活视频，满足 `ok-end-field` 最低 `1600×900` 分辨率要求。
- **终末地专用无头兼容层**：提供 Win32 / PySide6 / qfluentwidgets 无头 stub，以及 `EfBrowserInteraction`、`Mouse.py` 相对视角旋转与 `login_screenshot` Hook。
- **多方式登录 + 长效持久化**：支持鹰角通行证 **扫码登录**（`/api/cloudgame/login/qrcode` + `/api/cloudgame/login/qrcode/image`）、**手机号验证码 / 密码分步登录**（含 GeeTest 人机验证截图与交互）以及实时画面点击/拖拽操作，按 `account_tag` 持久化 Profile。
- **服务器维护监测 + 通知 + 多模态 LLM 识图**：对齐 `OK-WW` / `SRAServer` 外部 HTTP API、SSE 日志流与 `/openapi.json`。

---

## 2. 快速启动

### 2.1 Docker 一键部署

```bash
docker compose up -d --build
```

浏览器访问 `http://<服务器IP>:5076`（默认鉴权令牌见 `docker-compose.yml` 的 `OKEF_ACCESS_TOKEN`）。

### 2.2 本机无头启动

```bash
# 启动 Web 控制台 + HTTP API Server（默认 5076）
python main_headless.py --serve --host 0.0.0.0 --port 5076

# 单次运行日常任务并关闭浏览器
python main_headless.py --task DailyTask --exit
```

---

## 3. CLI 退出码规范

| 退出码 | 含义 |
| --- | --- |
| `0` | 任务执行成功 |
| `1` | 一般错误 |
| `20` | 检测到《云·终末地》或游戏服务器维护，已自动关闭浏览器并发送通知 |
| `21` | 云游戏登录态已过期，需重新扫码或短信登录 |

---

## 4. 常用 HTTP API 示例

```bash
BASE=http://127.0.0.1:5076
TOKEN=change-me

# 健康检查
curl "$BASE/api/health"

# 启动浏览器并检查登录态
curl -X POST -H "Authorization: Bearer $TOKEN" "$BASE/api/cloudgame/start" -d '{"account_tag":"default"}'
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/cloudgame/login/status"

# 获取扫码登录二维码
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/cloudgame/login/qrcode"
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/cloudgame/login/qrcode/image" -o qrcode.png

# 查看任务列表与 DailyTask 配置
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/tasks"
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/tasks/DailyTask/config"

# 运行日常任务
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  "$BASE/api/task/single" -d '{"task":"DailyTask","exit_browser_after":true}'
```

---

## 5. 接入 CloudGameManager

`CloudGameManager` 已内置 `okef` 适配器（默认内网端口 `15076`），可在 `CloudGameManager` 网页后台「游戏商店」中一键安装、启动、共享浏览器登录及队列调度。
