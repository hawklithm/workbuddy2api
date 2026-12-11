# Loomy 设备资料采集接入指纹沙盒

改动范围：**只改设备资料采集**（`device-evidence` 的静默续期）。Loomy 登录仍是纯 HTTP 流程，本次没有改动。

## 为什么要改

Loomy 的"更新设备资料"会在浏览器里加载腾讯 TDID SDK 采集设备票据。改动前 `EvidenceBrowser` 用的是系统 Chrome，**页面看到的是这台机器的真实设备**：真实 CPU 核数、真实 GPU、真实 Canvas 渲染。

实测数据（见 [TDID 分层验证](tdid-collection-layers-verification.md)）：94 个字段里 57 个是真机值。接入沙盒后能改写其中 29 个。

## 做了什么

三层改动，都很小：

| 文件 | 作用 |
| --- | --- |
| `loomy_sandbox_identity.py`（新增） | 账号 → 种子的绑定，复用现有 `DeviceIdentityStore` |
| `loomy_sandbox_browser.py`（新增） | 找到指纹浏览器、拼启动参数 |
| `loomy_evidence_browser.py` | `open()` 增加 `sandbox` 参数，有身份就用指纹浏览器 |
| `loomy_device_evidence.py` | `_refresh` 取账号绑定的身份传进去 |
| `loomy_accounts.py` | 删账号时解绑，避免身份残留 |

## 身份怎么绑定（按你的要求）

- **平台跟随宿主系统**：Windows 机器声明 `windows`，macOS 声明 `darwin`。不做跨系统伪装，避免被判定为异常设备。
- **其余特征从种子漂移**：CPU 核数、内存、GPU 型号、Canvas、Audio 都由 `--fingerprint=<种子>` 派生。
- **种子与账号绑定**：`sha256("loomy:" + account_id)` 取前 4 字节，落在 1..2e9。同一个账号永远同一个种子。
- **已有绑定直接复用**：绑定记录存在 `device-identities.sqlite3`，键是 `('loomy-sandbox', account_id)`。账号已绑定时直接读，不会重新生成。

实测（`loomy_sandbox_e2e.py`）：

```
账号 A 种子：488925398（重开存储后 488925398）
账号 B 种子：1923521371
平台：windows

账号 A 第 1 次： ua=Chrome/144  cores=8   gl=RTX 4060 Ti   webdriver=false
账号 A 第 2 次： ua=Chrome/144  cores=8   gl=RTX 4060 Ti   webdriver=false   ← 完全一致
账号 B       ： ua=Chrome/144  cores=18  gl=RTX 5090 Laptop   webdriver=false  ← 与 A 不同
```

## 配置

```powershell
# 指向解压后的指纹浏览器（必须是 144.x 线）
$env:LOOMY_SANDBOX_BROWSER = 'E:\fp-chromium\bin144\ungoogled-chromium_144.0.7559.132-1.1_windows_x64\chrome.exe'
$env:LOOMY_SANDBOX_VERSION = '144.0.7559.132'
```

不设置这两个变量时，行为与改动前完全一致（用系统 Chrome）。

## 为什么只接受 144 线

`loomy_sandbox_browser.py` 里有版本校验：`LOOMY_SANDBOX_VERSION` 不以 `14x.` 开头时**拒绝使用沙盒**。

原因见 [分层验证](tdid-collection-layers-verification.md)：150 版的 canvas 伪装补丁会让页面在第一次 `toDataURL()` 就死锁，而 TDID 采集正是这么做的。用 150 会导致 Loomy 授权页白屏，用户永远拿不到票据。

## 兜底行为

按你的选择：**沙盒不可用时回退到系统 Chrome**，保证功能不中断。

回退会真实发生在这几种情况：环境变量没设、路径不存在、版本不是 144 线、绑定存储不可用。发生时：

- 采集照常完成，但页面看到的是真实设备
- 日志记录 `loomy_device_evidence` 的 `sandboxed` 或 `host_browser`，可据此排查

如果客户要求"绝不暴露真实设备"，应把 `LOOMY_SANDBOX_BROWSER` 设为强制项，并检查日志里没有 `host_browser`。

## 边界：做到什么程度

| 项目 | 状态 |
| --- | --- |
| CPU 核数 / 内存 / GPU 型号 | ✅ 已改写 |
| Canvas / Audio 指纹 | ✅ 已改写 |
| `navigator.webdriver` | ✅ 已置 false |
| UA / 平台版本 | ✅ 已改写 |
| 屏幕分辨率 / DPR / 可用区域 | ✅ 已改写（CDP + 页面脚本补足） |
| 时区 / 语言 | ⚠️ 默认不改，可用环境变量开启 |
| WebGL 渲染像素（TDID 字段 4030） | ❌ **改不动**，来自真实 GPU |
| 错误指纹（TDID 字段 4018） | ❌ **改不动**，来自真实 JS 引擎 |

**结论：这降低了设备可关联性，但没有做到"完全禁止提取真实设备信息"。** WebGL 渲染像素和错误指纹仍是真机值，这两项无法从客户端伪造。

## 屏幕与时区怎么补的

fingerprint-chromium 不做 screen，所以用两层补足：

1. **CDP `Emulation.setDeviceMetricsOverride`**：设 `screenWidth`/`screenHeight`、视口、DPR。在导航前应用，页面首次渲染就能看到。
2. **页面脚本**：CDP 会忽略 `availWidth`/`availHeight`（实测传了也不生效），所以用 `Object.defineProperty` 覆盖 `Screen.prototype` 的这两个属性，保留任务栏高度。

屏幕从「按平台预设的真实机型池」里按种子挑选，例如 Windows 有 1366×768、1920×1080、2560×1440、3840×2160 等。同一账号永远同一块屏幕。

实测（真实 TDID 读取的四个字段）：

```
无仿真: f10=800x600    f22=800x600    f50=24  f49=1
有仿真: f10=1366x768   f22=1366x728   f50=24  f49=1
```

`f10` 是 `screen.width x height`，`f22` 是可用区域，`1366x728` = 768 减 40 像素任务栏。

**时区默认不动**。Loomy 授权页是从用户自己的网络访问的，时区与出口 IP 一致；如果强行改时区而 IP 不变，反而制造矛盾。需要时用：

```powershell
$env:LOOMY_SANDBOX_TIMEZONE = 'Asia/Shanghai'
$env:LOOMY_SANDBOX_LOCALE = 'zh-CN'
```

## 测试

```powershell
# 单元测试：身份绑定、启动参数、版本校验、回退
.\.venv\Scripts\python.exe -m pytest test_loomy_sandbox.py test_loomy_device_evidence.py -q

# 端到端：真跑指纹浏览器，验证身份按账号绑定
.\.venv\Scripts\python.exe research\browser_fingerprint_sandbox\loomy_sandbox_e2e.py
```

## 未验证

- **真实 Loomy 授权页**：本次验证的是浏览器启动与身份，没有走 `loomy.xunfei.cn` 的真实采集流程。
- **上游是否接受改写后的设备**：如果 TDID 服务端发现字段矛盾（例如声明的 GPU 与真实渲染像素不符），可能降级或拒绝。无法从客户端侧判断。
- **屏幕/时区仍是真机值**：这是已知缺口，未补。
