# Loomy TDID SDK 离线研究

此目录保存对 Loomy 页面使用的 TDID 2.10 SDK 的**未完成** Python 复刻和脱敏差分样例。它没有接入代理，不会生成有效设备票据；详见 [SDK 输入输出和剩余缺口](SDK_CONTRACT.md)与[分析证据](ANALYSIS.md)。

被分析的第三方 SDK 不存入仓库。需要运行依赖原始样本的测试或探针时，将 `TDID_SDK_PATH` 指向匹配 SHA-256 的 SDK 文件。未提供样本时，样本相关测试会跳过。差分样例只保存合成输入、字段名和类型，不包含账号凭据或实际设备资料。

```powershell
$env:TDID_SDK_PATH = 'E:\Temp\loomy-sdk-analysis\TDID-saas-cn-2.10.0-201000-700609B5173DE3D4-true-nolog-16-1_20261125143138.js'
.\.venv\Scripts\python.exe -m pytest research\loomy_tdid\test_tdid_codec.py -q -p no:cacheprovider
```

V8 数值对照测试使用本机 Node.js，在测试临时目录生成纯合成样例；未安装时会跳过。`probe.py` 和 `contract_probe.py` 需要 Windows 本机 Chrome；它们启动独立临时浏览器配置并阻断远端请求，仅用于离线观察。两者在目录根部生成的观察文件已加入此目录的 `.gitignore`；提交的脱敏基线位于 `fixtures/`。

`tdid_device.collect_device_fields` 可在调用方指定的 Chrome 中采集目前确认的设备字段；其中高熵 UA 字段在浏览器接口不可用时省略，字段 `73`、`74` 及 `40`、`48` 分别通过 `page_url`、`page_charset`、`page_dimensions` 显式提供 SDK 宿主页面信息。字段 `4030` 由采集到的 WebGL 渲染与 DOM 布局两部分组装，无法取得 WebGL 上下文或着色器失败时与原版一样省略该字段。它会访问本机浏览器、屏幕、图形和音频环境，返回值属于设备资料，应由调用方妥善处理。该函数不发送上报请求，也不覆盖 SDK 的所有字段或异常分支。

`tdid_audio.collect_audio_buffers` 可独立重放两组已观察的离线音频图；它返回可能具有设备识别性的采样数据；256 样本分支已用于计算字段 `4008`，44100 样本分支及其对应字段仍在分析，尚未接入完整注册流程。
