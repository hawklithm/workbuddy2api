# TDID 采集链路验证：能跑通，但分三层看

实测时间：2026-12-11（北京时间）。用真实 TDID 2.10 SDK（`SHA-256 928b203e…1b18`），按 Loomy 的调用方式 `init({channel:109171})` + `getDeviceTokenV2()`，把"采集能否跑通"拆成三层分别验证。

脚本：[`tdid_layers.py`](../research/browser_fingerprint_sandbox/tdid_layers.py)

---

## 结论：144 版能跑通，150 版不行

| 内核 | L1 采集 | L2 组包并发出请求 | L3 拿到票据 |
| --- | --- | --- | --- |
| 原版 Chrome 158 | ✅ canvas×5 | ✅ 已发出 | ✅ **271 字符** |
| **指纹浏览器 144** | ✅ canvas×5 | ✅ 已发出 | ✅ **271 字符** |
| **指纹浏览器 150** | ❌ **1 秒内无响应（死锁）** | — | — |

三层拆开后，之前"跑不通"的说法需要修正：

- **L1 采集**：144 版完全正常，SDK 执行了 5 次 `toDataURL()` 且全部成功返回。上一轮已实测能采出 **95 个字段**（原版 94 个）。
- **L2 组包**：144 版成功加密组包并向 `https://browsertdidticket.m.qq.com/jprx/1941` 发出 POST。
- **L3 票据**：**联网后拿到了 271 字符的真实 `deviceToken`**。

**150 版在 L1 就崩了**：页面在 1 秒内失去响应，连第一次 Canvas 采集都完不成。这印证了上一轮的死锁结论——不是网络问题，是浏览器本身的 bug。

---

## 关键修正：L3 之前失败是我的测试方法造成的

上一轮和本轮前半段，L3 都返回 `ret=-1006 err=network failed`，原因是**我自己加了 `--host-resolver-rules=MAP * 0.0.0.0` 把外网全拦了**——那是为了不让设备值离开本机。去掉这个限制后，原版和 144 版都正常拿到票据。

所以准确说法是：

> 采集链路（L1→L2）在 144 版上一直是通的；L3 之前的失败是测试隔离手段造成的，不是产品缺陷。

---

## 这对 Loomy"更新设备资料"意味着什么

现有代码 [`loomy_device_evidence.py`](../src/codebuddy_proxy/loomy_device_evidence.py) 的流程是：申请 `device-evidence/requests` → 打开官方授权页 → 用户在页面里完成 TDID 采集 → 代理轮询 `device-evidence/result` 拿票据。**采集是 Loomy 官方页面在用户自己的浏览器里做的**，不是代理启动的浏览器。

这带来两个直接结论：

1. **换指纹浏览器不会自动改变现有流程**。`loomy_device_evidence.py` 不启动浏览器，它只轮询结果。要让采集跑在沙盒里，需要把用户引到沙盒浏览器打开授权页——这是产品集成层面的改动，不是改个参数。
2. **如果做这个集成，必须选 144 版**。150 版会让 Loomy 授权页直接卡死，用户看到白屏，永远拿不到票据。

---

## 产品决策：要不要让 Loomy 采集跑在沙盒里

从实测数据看，这里有真实的取舍：

| 方案 | 采集能否完成 | 设备信息 | 风险 |
| --- | --- | --- | --- |
| 现状：用户自己浏览器 | ✅ | **真实设备全部暴露** | 与"禁止第三方提取"的产品目标冲突 |
| 沙盒 144 版 | ✅ 已验证 | 29/94 字段被改写 | 可能被判新设备，需重新验证 |
| 沙盒 150 版 | ❌ **死锁** | — | 不可用 |

注意：TDID 的 `4030`（WebGL 渲染像素）和 `4018`（错误指纹）**在 144 版里仍是真机值**，这两项无法通过补丁伪造。所以沙盒能降低可关联性，但**做不到"完全禁止提取真实设备信息"**。

---

## 复现方式

```powershell
# 默认：拦断外网，只验证 L1/L2（设备值不出机器）
.\.venv\Scripts\python.exe research\browser_fingerprint_sandbox\tdid_layers.py

# 允许联网，验证 L3 能否拿到真实票据（会真的请求腾讯服务器）
$env:TDID_ALLOW_NET='1'
.\.venv\Scripts\python.exe research\browser_fingerprint_sandbox\tdid_layers.py
```

默认模式用 `--host-resolver-rules` 把所有非回环域名解析到 `0.0.0.0`，SDK 能组包但拿不到票据，设备值不离开本机。

## 本次未验证

- **Loomy 真实授权页**：本次用本地页面加载 SDK，没有走 `loomy.xunfei.cn/auth/desktop/device-evidence` 官方流程。
- **票据是否被服务端接受**：拿到了 271 字符的 `deviceToken`，但没有用它去调 Loomy 的业务接口验证有效性。
- **服务端风控**：TDID 服务端是否会发现字段矛盾（UA 说 macOS 但时区上海）并降级，无法从客户端侧判断。
- **150 版死锁的根因**：只确认了与 canvas 伪装补丁相关（`--disable-spoofing=canvas` 可绕过），没有定位到具体代码。
