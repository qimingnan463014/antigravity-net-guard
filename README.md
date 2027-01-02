# Antigravity Net Guard

面向 **Windows + FlClash / Mihomo (Clash Meta)** 的轻量级后台自动换网守护工具。专门解决 **“普通外网能正常访问、代理节点测速也是绿的，但 Google Antigravity 依然报 `Agent terminated due to error` / `User location is not supported`”** 的痛点。

---

## 为什么需要它？

很多代理节点的机房 IP 虽然被 Cloudflare 识别为美国/新加坡/日本，且 `gstatic/generate_204` 延迟测速全绿，但 **Google 自身的 GeoIP 会将其判定为受限地区（如 `IRN`、`CHN`、`HKG`）**，导致 Antigravity 接口直接返回 `HTTP 400 (User location is not supported)` 或 Hysteria2 长连接触发 `unexpected EOF` 断流。

代理软件自带的“自动选择 / 故障转移”只测 `generate_204`，无法感知 Google 地区风控，因此不会自动切换。

---

## 核心功能

- **Google 原生同源 GeoIP 真探针**：直接探测 `gemini.google.com` 的真实 Google GeoIP 地区码（如 `2,1,200,"USA"` vs `2,1,200,"IRN"`）以及 Google AI API 端点可达性，彻底告别“Cloudflare 说是美国、Google 却拒连”的假绿灯。
- **双触发毫秒级感知**：
  - **日志实时监听**：自动跟踪 `%APPDATA%\Antigravity\logs` 下最新的 `*language_server*.log`，一旦出现地区受限或 `unexpected EOF` / `Agent terminated due to error` 报错立刻触发换网。
  - **后台周期巡检 + 手动切换即时同步**：每 20 秒主动探测健康度，每 2 秒同步一次本地 9090 活跃节点（在 FlClash 手动点选节点后托盘即时跟着变）。
- **智能筛选 + 自动踢断旧连接**：
  - 自动发现主策略组（留空 `target_group` 即可自动适配任意机场订阅名），自动过滤非实体组与“剩余流量/到期提示”等公告假节点。
  - 8 线程并发初筛活节点 → 按偏好地区与延迟排序 → 切换节点后自动调用 `DELETE /connections` 强制踢断 TUN 下的旧长连接 → 验证新节点真正通过 Google 地区校验后才停止轮换。
- **全灭休眠退避机制**：
  - 当遇到机场全线波动或本地临时断网、所有节点都 ping 不通时，自动进入 **3 分钟休眠倒计时**（`all_down_retry_sec: 180`），不空转耗电；到期自动清空短期超时黑名单重新扫描直到恢复有网（期间可随时右键或按热键立刻唤醒）。
- **忘开 FlClash 自动静默待机**：
  - 没开 FlClash 或未开 9090 控制器时，显示灰色图标安静待机（CPU ≈ 0%，不弹烦人报错）；等你打开 FlClash 后 10 秒内自动无缝接管。
- **零额外 GUI 依赖 + 托盘一键操作**：
  - 纯 Python 标准库 + `requests` / `Pillow` / `PyYAML` + Win32 `ctypes` 实现无黑框系统托盘、气泡通知、全局快捷键（`Ctrl + Alt + Shift + N` 一键换网）以及**托盘右键内置“开机自动启动”开关**。

---

## 快速开始

### 第一步：在 FlClash 中开启外部控制器
1. 打开 **FlClash** → 左侧 **工具** → **常规**（或基本配置）。
2. 开启 **外部控制器（External Controller）**（默认监听 `127.0.0.1:9090`；如果启用了 `secret`，程序会自动从 `%APPDATA%\com.follow\clash\config.yaml` 读取同步）。

### 第二步：启动守护程序（任选一种）

#### 方式 A：直接运行单文件 EXE（推荐，免装 Python）
1. 前往本仓库 **Releases** 下载 `AntigravityNetGuard.exe`（或在本机运行 `.\build_exe.ps1` 自行打包）。
2. 双击 `AntigravityNetGuard.exe` 即可直接常驻 Windows 右下角系统托盘（首次运行会自动在同目录生成 `config.json`）。
3. 右键托盘绿色 **A** 图标 → 勾选 **开机自动启动** 即可。

#### 方式 B：从源码运行
```powershell
pip install -r requirements.txt

# 单次诊断检查（查看 9090 连通性与当前节点 Google 真实地区）
python tray_app.py --check-only

# 无黑框启动到系统托盘
wscript.exe .\start_guard.vbs

# 或一键安装开机自启并立即启动
powershell -ExecutionPolicy Bypass -File .\install_autostart.ps1 -StartNow
```

---

## 托盘图标颜色说明

| 图标颜色 | 状态 | 说明 |
|---|---|---|
| 绿色 | `RUNNING_OK` | 当前节点正常，Google 真实地区与 API 端点均通过验证 |
| 黄色 | `SWITCHING` | 正在并发筛活、切换节点并校验 Google 地区可用性 |
| 红色 | `ALL_DOWN_SLEEPING` | 全部节点暂不可用，休眠 3 分钟等待自动重试（右键可立即唤醒） |
| 灰色 | `CONTROLLER_OFFLINE` / `PAUSED` | FlClash 未打开 / 9090 未开启（静默待机），或已手动暂停 |

> **提示**：通过外部控制器 API 切完节点后，底层流量会立即生效，但 FlClash 客户端窗口里的高亮卡片可能不会同步跳动，请以**托盘图标悬停/右键菜单显示的当前节点**为准。

---

## 常用快捷键与配置

- **全局一键换网**：`Ctrl + Alt + Shift + N`（可在 `config.json` 的 `hotkey` 字段修改）
- **核心配置项**（`config.json`）：
  - `target_group`：默认 `""` 自动识别第一个主选择组，也可手动指定策略组名。
  - `all_down_retry_sec`：全节点不可达时的休眠重试间隔（默认 `180` 秒）。
  - `blocked_countries`：拒绝的地区列表（默认排除 `CN/HK/MO/RU/IR/KP/SY/BY/CU`）。
  - `cooldown_geo_block_sec` / `cooldown_timeout_sec`：地区被拒冷却（30 分钟）/ 超时断流冷却（10 分钟）。
- **本地私密配置覆盖（`config.local.json`）**：
  - 每个人在 FlClash 中开启外部控制器时都会生成**不同的随机密钥**。如需手动固定 `controller_secret`、`target_group` 或关闭 `auto_discover_flclash_config`，建议在同目录新建 `config.local.json`（已被 `.gitignore` 忽略，不会被误提交到 GitHub），程序启动时会自动用其中的字段覆盖 `config.json`。

## 运行测试

```powershell
python -m unittest test_guard.py -v
```
