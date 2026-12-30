# mrec · 本地优先的会议记录器

<p align="center">
  <strong>录下声音与屏幕变化，把一场会议整理成可搜索、可离线打开的图文纪要。</strong><br>
  Windows 桌面端 · 双轨音频 · 关键帧抓屏 · 全局快捷键 · 可替换的 AI 角色 · 本地数据
</p>

> **项目状态：v0.1.0（Alpha）**。P0–P2 的功能已实现，并通过合成素材 / 模拟服务测试；P3 已交付单文件报告、启动脚本与 Windows 系统托盘常驻模式，导入已有视频等扩展见[路线图](#路线图)。真实云端 AI 调用需要你自己的 API Key 与一次手动验证，仓库不包含任何密钥或真实会议数据。

## 为什么是 mrec

大多数会议工具只留下一个录像文件或一段没有上下文的转写。mrec 把会议拆成三种可追溯的事实：

- **声音**：系统声与麦克风分轨采集，保留暂停/恢复后的连续时间轴。
- **画面**：检测全屏共享中的场景变化，只保留发生变化的关键帧，而不是录一整段视频。
- **纪要**：会后异步调用可配置的 ASR、OCR、视觉理解与 LLM，生成带时间戳、截图与说话人轨标记的报告。

录制与 AI 处理解耦：录制时不需要联网，AI 失败也不会破坏原始素材；重新处理会命中缓存，只补失败的部分。

## 功能

| 模块 | 已实现能力 |
| --- | --- |
| 采集 | WASAPI 系统声回环 + 麦克风双轨；48 kHz WAV；全局快捷键开始/暂停/恢复/标记/停止/自动截图开关；主显示器全屏抓屏 |
| 音频设备 | 系统设置页下拉选择系统声/麦克风设备（自动标注系统默认）；「测试」按钮实际打开设备测量 0.9 秒电平并给出 dBFS 结论 |
| 关键帧 | 场景差异 + 感知哈希去重；画面稳定后再抓帧；手动标记兜底；事件与关键帧 JSONL 落盘 |
| 会话 | 单一写入者的状态机；原子写；异常退出后启动恢复（`interrupted`）；历史列表、重命名标题、删除、处理 |
| AI 管线 | 四角色独立配置（ASR / OCR / Vision / LLM）；MiniMax 原生 ASR 与 OpenAI 兼容 Chat Completions；429/5xx/超时重试；断点缓存；原始素材保护 |
| 报告 | 离线双栏 `report.html`（搜索、时间轴、关键帧索引、截图放大、折叠）；`export.html` 单文件内嵌图片；Markdown / Word / PDF 导出 |
| 控制台 | 离线原生 HTML/CSS/JS；主控台、历史与报告预览、系统设置页（AI 服务商与模型合并成一张卡片、系统代理可编辑）、连接测试、密钥脱敏、SSE 实时状态 |
| 托盘 | Windows 系统托盘常驻；双击图标打开控制台；右键菜单「打开 mrec 控制台 / 导入已有视频… / 停止自动截图 / 开启自动截图 / 退出 mrec」；退出时优雅停止本地服务 |
| 隐私 | 仅监听 `127.0.0.1`；无遥测；密钥可用环境变量占位；`config.yaml` 与 `data/` 不入库 |

## 快速开始

### 环境要求

- **Windows 10/11**（采集依赖 Windows WASAPI；其他系统仅可运行部分单元测试）
- **Python 3.11+**（推荐 3.12）
- **FFmpeg / ffprobe** 在 `PATH` 中（会后转码、静音检测与切片、音视频处理）
- 可用的麦克风与扬声器；要抓取会议画面时，请保持共享窗口可见（最小化窗口无法抓取内容）

安装 FFmpeg（任选其一）：

```powershell
winget install --id Gyan.FFmpeg -e
# 或：scoop install ffmpeg
```

### 安装与启动

```powershell
git clone https://github.com/fenghaichao/meeting-recorder.git
cd meeting-recorder

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

Copy-Item config.example.yaml config.yaml

# 推荐：密钥只放环境变量，不写进配置文件
$env:MINIMAX_API_KEY = "sk-your-minimax-key"
$env:DEEPSEEK_API_KEY = "sk-your-deepseek-key"

.\.venv\Scripts\python.exe -m mrec --open
```

浏览器打开 <http://127.0.0.1:8765>。也可以直接双击 `start-mrec.bat`；`start-mrec.vbs` 会以系统托盘模式在后台无黑窗启动。

> 首次启动会自动创建数据目录。若默认端口被占用，可用 `--port 8766` 指定其他端口；`--host` 只接受回环地址，这是有意的安全限制。

### 系统托盘常驻（Windows）

双击仓库根目录的 `start-mrec.vbs`，或在终端运行：

```powershell
.\.venv\Scripts\python.exe -m mrec --tray
```

- 启动后不会弹出黑色控制台窗口，mrec 以常驻进程运行，图标位于任务栏右下角的通知区域。Windows 11 默认可能把它收在 `^` 里；可在「设置 → 个性化 → 任务栏 → 其他系统托盘图标」中打开 mrec，或直接把图标拖到任务栏上常显。
- **双击托盘图标**：在默认浏览器打开当前控制台地址（如 <http://127.0.0.1:8765>）。
- **右键托盘图标**：选择「打开 mrec 控制台」「导入已有视频…」「停止自动截图」「开启自动截图」或「退出 mrec」。退出会同时停止本地服务并移除图标；两个自动截图菜单项按当前录制状态与开关实时置灰，无活跃录制时均不可点。
- 如果 mrec 已在常驻运行，再次双击启动入口只会打开浏览器，不会重复启动服务或叠加图标。
- 如需登录后自动常驻，可给 `start-mrec.vbs` 创建快捷方式并放入 `Win + R` → `shell:startup` 目录（本仓库不会自动修改系统启动项）。

### 录制一场会议

1. 在控制台确认连接状态与录制状态为「空闲」。
2. 在首页「开始录制」区域确认「自动截图」勾选框（默认勾选）：点击「开始录制」按钮时按当前勾选状态决定本次录制是否自动抓屏；通过全局快捷键 `Ctrl+Alt+R` 开始时恒默认开启自动截图。首次使用请允许系统音频设备访问。
3. 共享屏幕讲解时，mrec 自动抓取变化后的关键帧；也可按 `Ctrl+Alt+K` 手动标记。录制/暂停中可在首页勾选框、托盘右键菜单或 `Ctrl+Alt+Z` / `Ctrl+Alt+X` 随时关闭或重新开启自动截图；关闭期间仍可手动截图，重新开启后从开启时刻重新计时。
4. 中途离开可按 `Ctrl+Alt+P` 暂停，`Ctrl+Alt+S` 停止。**关闭浏览器标签页不会停止录制**；重新打开页面会从后端状态恢复显示。
5. 录制结束后在历史会话中点击「生成纪要」。处理完成后可预览报告或导出。

默认快捷键（可在控制台「系统设置 → 采集、快捷键与高级设置」中修改，也可直接改 `config.yaml` 的 `hotkeys`）：

| 动作 | 默认值 |
| --- | --- |
| 开始录制 | `Ctrl+Alt+R` |
| 手动标记 | `Ctrl+Alt+K` |
| 暂停 / 继续 | `Ctrl+Alt+P` |
| 停止 | `Ctrl+Alt+S` |
| 停止自动截图 | `Ctrl+Alt+Z` |
| 开启自动截图 | `Ctrl+Alt+X` |

> 暂停期间不写入新的音频与自动关键帧，恢复后时间轴连续；自动截图关闭期间不抓屏、不自动留帧，但录音与手动标记不受影响；停止后的会话才能启动 AI 处理。

## 配置

配置文件为仓库根目录的 `config.yaml`（由 `config.example.yaml` 复制而来，已被 `.gitignore` 忽略）。也支持 `--config path/to/config.yaml`。

### AI 角色与默认分配

控制台左侧菜单「系统设置」页把四个角色合并成一张卡片：卡片顶部是角色页签（语音转写 / 文字识别 / 视觉理解 / 纪要生成），页签里先选**服务商**，再选该服务商提供的**模型**。切换服务商会自动带上官方端点与协议，并自动选中该角色在该服务商的**最低档模型**（成本最低的那一档）；模型下拉里同时列出标准档与旗舰档，也可以选「自定义模型…」手填 ID。

| 角色 | 默认协议 | 默认服务 / 模型 | 用途 |
| --- | --- | --- | --- |
| `asr` | `minimax_asr` | MiniMax 中国站 `/v1/speech_to_text` · `asr-1.0` | 双轨音频切片转写、时间戳拼接；`mixed` 单轨可选整段单请求 + 说话人分离 |
| `ocr` | `openai` | DeepSeek `https://api.deepseek.com` · `deepseek-flash` | 关键帧文字提取（走多模态聊天接口） |
| `vision` | `openai` | MiniMax `https://api.minimax.cn/v1` · `MiniMax-M3.1-Flash` | 仅对图表等需要理解的帧做画面描述（`only_for: chart`） |
| `llm` | `openai` | MiniMax `https://api.minimax.cn/v1` · `MiniMax-M3.1-Flash` | 汇总摘要、待办、风险、关键帧索引 |

每个角色都有独立的 `provider`、`protocol`、`base_url`、`api_key`、`model`、`timeout_s`、`max_retries`。`api_key` 可以写 `${ENV_NAME}` 占位符，也可以留空后在控制台配置页填写。`timeout_s` 范围为 5–900 秒；其中 `ai.asr.timeout_s` 上限放宽到 3600 秒，用于整段长录音单请求。

`ai.asr` 还支持整段单请求与说话人分离：

- `diarize_mixed`（默认 `false`）：仅对 `mixed` 单轨（如导入的视频混音）生效。开启后不再按 `chunk_minutes` 切片，而是把整段 `mixed.flac` 作为一次请求发送；协议为 `openai` 时附加表单字段 `spk=true`，服务端返回的 `spk0`/`spk1` 等说话人标签会映射为报告中的「说话人 1」「说话人 2」…。开启 `diarize_mixed: true` 时 `timeout_s` 自动按 3600 生效（无需手调）。`sys`/`mic` 双轨录制路径不受影响，始终按 `chunk_minutes` 分片且不传 `spk`。
- `diarize_max_minutes`（默认 120，范围 1–480 分钟）：`mixed` 音轨允许整段单请求的最大时长；超过该时长时记录一条警告并回退到原来的分片逻辑（不传 `spk`，说话人保持 `unknown`）。

> **MiniMax 的两类密钥不能混用**：订阅 Key（M Plan / Coding Plan，前缀 `sk-cp-`，<https://platform.minimax.cn/console/plan>）只用于 M 系列模型（如 `MiniMax-M4`）；按量付费 Key（平台 API，前缀 `sk-api-`，<https://platform.minimax.io/console/api-key>）用于普通对话模型与 ASR 转写（`asr-1.0`）。系统设置页在 API Key 下方会列出这两类密钥的适用范围，「测试连接」返回 401 时也会直接指出当前密钥属于哪一类、该换哪种。

### 服务商与模型目录

系统设置页下拉框里的目录集中在 `mrec/core/model_catalog.py`（页面通过 `GET /api/model-catalog` 读取），已收录这些中国主流服务商：

| 服务商 | 官方端点 | 覆盖角色 | 最低档模型 |
| --- | --- | --- | --- |
| MiniMax（国内站） | `https://api.minimax.cn/v1` | 转写 / 识别 / 视觉 / 纪要 | `asr-1.0`、`MiniMax-M3.1-Flash` |
| DeepSeek | `https://api.deepseek.com` | 识别 / 视觉 / 纪要 | `deepseek-flash` |
| Kimi（月之暗面） | `https://api.moonshot.cn/v1` | 识别 / 视觉 / 纪要 | `kimi-k3` |
| 阿里云百炼（通义千问） | `https://dashscope.aliyuncs.com/compatible-mode/v1` | 转写 / 识别 / 视觉 / 纪要 | `qwen-audio-3.1-asr-flash`、`qwen3.8-flash` |
| 智谱 GLM | `https://open.bigmodel.cn/api/paas/v4` | 转写 / 识别 / 视觉 / 纪要 | `GLM-ASR-2512`、`GLM-4.7-Flash` |
| 火山方舟（豆包） | `https://ark.cn-beijing.volces.com/api/v3` | 识别 / 视觉 / 纪要 | `doubao-seed-2-0-mini-260428` |
| 腾讯混元 | `https://api.hunyuan.cloud.tencent.com/v1` | 转写 / 识别 / 视觉 / 纪要 | `hy-asr-3.0`、`hy4-flash` |
| 硅基流动 SiliconFlow | `https://api.siliconflow.cn/v1` | 转写 / 识别 / 视觉 / 纪要 | `FunAudioLLM/SenseVoiceSmall`、`Qwen/Qwen2.5-7B-Instruct` |
| 公司内网 GLM 网关 | `http://10.10.1.226:1120/v1` | 纪要 | `glm-5.3-flash` |

每个服务商下拉里还有「自定义（OpenAI 兼容）」，用于接入目录之外的兼容网关：手填服务商标识、端点与模型 ID。

**重要说明**

- 目录里的端点与模型 ID 按 2026-12 可查的官方文档整理，集中放在 `mrec/core/model_catalog.py`（默认值在 `mrec/core/config.py` 与 `config.example.yaml`）。服务商可能调整模型名或协议，上线前请在系统设置页点「测试连接」，必要时改成你账号可用的模型；模型下拉里标着「未核实」的条目表示官方文档尚未逐条确认。
- DeepSeek 官方没有公开的独立 ASR 端点；本项目默认用 MiniMax 做 ASR、DeepSeek 做 OCR、MiniMax 做视觉与纪要，也可以按角色替换成任意兼容服务。
- MiniMax ASR 协议与 OpenAI `/audio/transcriptions` **不同**：前者是 `/speech_to_text` multipart（`model` + `file`），后者是 `/audio/transcriptions`。不要把 MiniMax 的 Key 配到 `openai` 协议的 ASR 上。
- MiniMax `MiniMax-M3.1-Flash` 的思考模式只能开启；适配器不会发送它不支持的 `temperature` / `top_p` 给该模型。`llm.temperature` 仅用于兼容的 OpenAI 风格模型。
- OCR 走 OpenAI 兼容多模态聊天接口；不同服务对图片格式/大小限制不同，失败会在处理状态与日志中可见，不会破坏原始素材。
- 「公司内网 GLM 网关」是内网 LiteLLM 代理，只开放纯文本对话（实测 `glm-5.3-flash` / `glm-5.3` / `glm-5.2` / `glm-5.1` / `claude-sonnet-4-5` 可用）：网关没有多模态模型（图片输入返回 400），也没有 ASR 模型，因此只列在「纪要生成」角色下；转写与识别仍需外部服务商。

### 采集与其它配置

```yaml
capture:
  probe_interval_ms: 1000   # 场景探测间隔
  probe_width: 480          # 探测缩略图宽度
  scene_threshold: 0.15     # 像素变化阈值
  phash_threshold: 5        # 感知哈希汉明距离阈值
  max_gap_s: 60             # 超过此时长未变化也会补一帧
  settle_ms: 800            # 场景稳定等待时间
  jpeg_quality: 92
  audio_rate: 48000
  keep_wav: false           # 处理成功后是否保留临时 WAV
  speaker: ""               # 留空=默认系统扬声器（回环）；建议在系统设置页下拉选择
  microphone: ""            # 留空=默认麦克风；建议在系统设置页下拉选择
hotkeys: { ... }
proxy: ""                   # 留空=直连，不使用系统/环境代理；可填 http:// 或 https:// 代理地址
server:
  host: 127.0.0.1           # 只允许回环地址
  port: 8765
  data_dir: data            # 相对 config.yaml 所在目录
processing:
  auto_start: false         # 停止后是否自动启动 AI 管线
```

`speaker` / `microphone` 直接写设备名字很容易填错（名称里带括号和厂商后缀，还可能随时被系统改掉）。系统设置页「采集、快捷键与高级设置 → 音频与设备」提供：

- **下拉选择**：读取本机真实设备列表，每项标注声道数与「系统默认」；留空即跟随 Windows 默认设备。列表里找不到当前配置值时，会保留该项并标注「当前配置，设备列表中未找到」，不会静默改写你的配置。
- **设备测试**：点「测试」会真正打开该设备 0.9 秒，测量峰值/均方根电平，用 dBFS 与电平条告诉你设备是否可用、是否真的有声音。系统声测试走 WASAPI 回环，所以测试期间请让会议软件或播放器出声；麦克风测试请对着麦克风说话。
- 录制进行中不能测试设备（接口返回 409），避免与采集线程抢占同一台设备。
- 若列表读不到（未安装 `soundcard`、驱动异常等），下拉会保留「留空使用系统默认…」并显示具体错误，录制仍可按默认设备进行。
- 设备枚举依赖 Windows COM 公寓：`soundcard` 在首次导入它的线程上初始化 COM，若那个线程被回收，进程会失去唯一的 MTA 公寓，后续枚举会报 `0x800401f0`。本项目让每个接触音频的线程各自初始化 COM（MTA）并在服务启动时预热，主线程长期持有公寓；枚举失败时还会自动重建 COM 并重试一次。

## 故障排查

系统设置页点「测试连接」失败时，按现象对号入座：

| 现象 | 含义 | 处理 |
|---|---|---|
| `HTTP 401` / `invalid api key` | 请求已到达服务商，是密钥本身无效 | 到服务商控制台重新生成 Key，更新 `ai.<角色>.api_key`，或改用环境变量 `${MINIMAX_API_KEY}`。MiniMax 还要注意订阅 Key（`sk-cp-`）与按量付费 Key（`sk-api-`）不能互换 |
| `HTTP 403` / `model not found` | 密钥有效，但账号没有该模型权限 | 换成账号可用的模型名 |
| 连接超时 / 连接被拒绝 | 网络无法直达服务商，或配置的代理不可用/拒绝了该域名 | 到系统设置页「系统代理」卡片检查：留空即直连；填写了代理时确认地址可用，或清空后保存恢复直连 |

**系统代理**：mrec 默认**直连**——AI 请求、连接测试与检查更新都不会读取系统或环境代理（`HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY` 以及 Windows 注册表系统代理），也不会修改你的环境变量或系统设置。需要代理时，在系统设置页「系统代理」卡片填写 `http://` 或 `https://` 代理地址（必须包含 host，例如 `http://127.0.0.1:19999`）后保存；之后 mrec 的所有出站 HTTP(S) 请求都会无条件走该代理，不受 `NO_PROXY` 或系统 `ProxyOverride` 绕过规则影响。该值保存在 `config.yaml` 顶层 `proxy`，也可直接编辑配置文件；留空或纯空白即恢复直连。非法地址会被拒绝并返回错误，不会静默回退。

## 数据与隐私

所有数据默认保存在本机 `data/sessions/<session_id>/`：

```
meta.json            # 会话元数据、状态、时长、错误
audio/
  sys.wav            # 系统声回环（默认处理后删除，keep_wav=true 可保留）
  mic.wav            # 麦克风
  mixed.wav          # 导入视频的混合音轨（默认处理后删除）
frames.jsonl         # 关键帧与触发原因（事实记录）
marks.jsonl          # 手动标记
frames/              # JPEG 关键帧图片
transcript.json      # AI 转写与时间戳
frames_ai.json       # 每帧 OCR / 视觉理解结果
summary.json         # 结构化纪要
summary.md           # 纪要 Markdown
report.html          # 离线报告（相对路径引用 frames/）
export.html          # 单文件报告（图片 base64 内嵌）
report.md / report.docx / report.pdf
cache/               # 分片转写与逐帧 AI 结果缓存，用于断点续跑
```

- **不会上传**：除配置的 AI 请求外，mrec 不向任何服务发送遥测。音频、截图与报告只存在本机，除非你自己调用 AI 服务。
- **更新检查（可选，默认关闭）**：开启 `update.auto_check` 或点击界面上的「检查更新」时，只会向 GitHub Releases 接口读取最新版本号；同样默认直连，配置 `proxy` 时经该代理请求；不上传任何会议数据，也不会自动下载或安装更新。
- **AI 请求会发送什么**：ASR 接收音频切片；OCR/Vision 接收关键帧图片；LLM 接收转写与帧描述摘要。请按你的会议内容与合规要求选择服务商。
- **密钥**：不写入日志、不进入 Git、不经 API 明文回显。前端只能看到 `***` 掩码或占位符。
- **录制告知**：录制会议前请取得参会者同意并遵守适用法律。公开仓库中不要提交真实会议素材或 `config.yaml`。

## 开发与测试

```powershell
.\.venv\Scripts\python.exe -m pip install pytest ruff
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check mrec tests
```

测试全部使用合成音频、生成的图片与假 HTTP 客户端；**不会发起真实云端请求**。覆盖：

- `tests/test_core.py`：配置校验/环境变量展开/密钥脱敏、原子写、状态机与时钟。
- `tests/test_capture.py`：真实音频写入/暂停恢复（假 soundcard）、关键帧判定、会话服务状态机与恢复。
- `tests/test_server.py`：HTTP API、SSE、配置保存/脱敏、路径穿越保护、音频设备与设备测试接口。
- `tests/test_import_video.py`：导入视频的抽帧间隔/帧数上限、混合音轨生成与导入服务流程（需要 ffmpeg 的用例会自动跳过）。
- `tests/test_update.py`：版本号解析与比较、GitHub Release 查询、网络失败降级与结果缓存。
- `tests/test_audio_devices.py`：设备枚举（含设备 id 与默认设备）、设备试录的电量测量与各类失败分支。
- `tests/test_ai.py`：客户端重试/错误分类、ASR 协议差异、ffmpeg 合成 WAV 的转码/切片、缓存、全管线与真实 ReportBuilder 集成。
- `tests/test_report.py`：离线 HTML/单文件/Markdown/Word/PDF 渲染、时间轴归位、转义与降级。
- `tests/test_tray.py`：托盘菜单与消息分发、已有实例检测、退出时停止后台服务、图标资源完整性。
- `tests/test_proxy.py`：默认直连时忽略/畸形环境代理与 `NO_PROXY`、显式 `proxy` 挂载到 HTTP(S) 客户端、连接测试与更新检查的代理接线。

### 真实环境冒烟

在没有真实 API Key 的情况下，已验证：Windows 真实音频回环与麦克风录制、Pillow 抓屏、手动标记、服务启动与静态页面、报告渲染、真实系统托盘图标注册、双击打开控制台 URL、右键菜单退出并停止本地服务。云端 AI 端到端仍需你填入可用 Key 后，在控制台点击「测试连接」再跑一次「生成纪要」；这是外部凭据依赖，不是自动化测试的一部分。

## 已知限制

- **仅 Windows**：WASAPI 与部分采集实现依赖 Windows；非 Windows 平台不在 v0.1 支持范围。
- **全屏抓取而非视频录制**：抓的是主显示器全屏变化关键帧；被最小化或切到后台的会议窗口无法单独抓取。多显示器、指定窗口抓取尚未实现。
- **回环设备差异**：蓝牙耳机或部分声卡驱动的 WASAPI loopback 可能无声或报错。控制台会展示音轨错误；请切换到可用的扬声器/耳机，或参考系统「立体声混音」。
- **外放回声**：用扬声器外放并同时录麦克风可能把自己的声音重复录入；建议戴耳机。
- **ASR 时间精度**：切片在静音点切分并拼接，受服务返回时间戳粒度影响；并非逐词强制对齐。不同服务的转写质量与语言支持由服务商决定。
- **说话人分离**：当前仅以双轨标记（系统声/麦克风）区分来源；不做声纹聚类或多人说话人分离。导入视频只有一条混合音轨，转写中的说话人会标为「未知说话人」。
- **AI 输出需复核**：自动纪要是草稿，可能存在遗漏或误读，请以原始转写与截图为依据。
- **导入视频**：导入 MP4 等视频需要本机安装 `ffmpeg`/`ffprobe`；按固定间隔抽帧（默认 60 秒），不做镜头切分，且无法区分多人说话人。
- **设备选择**：设备选择 UI 已提供，但仅列出 `soundcard` 能枚举到的 WASAPI 设备；某些虚拟声卡不会出现在列表中，此时仍需手填名称。
- **托盘模式仅 Windows**：系统托盘依赖 Win32 通知区域；Linux/macOS 请使用普通控制台模式。
- **代理仅支持单个 HTTP(S) 地址**：应用级 `proxy` 只接受 `http://`/`https://` 地址，不支持 SOCKS、PAC 或按域名分流，也不读取系统/环境代理；需要分流或系统代理时请使用外部代理工具。

## 路线图

- [x] P0 采集骨架：双轨录音、关键帧、会话状态机、最小控制台
- [x] P1 关键帧时间轴、SSE、会话恢复与历史
- [x] P2 四角色 AI 配置、连接测试、ASR/OCR/Vision/LLM 管线、断点缓存、离线 HTML 报告
- [x] P3（部分）单文件 HTML、Markdown/Word/PDF 导出、启动脚本、Windows 系统托盘常驻
- [x] P3 导入已有 MP4 并复用时间轴/报告管线
- [x] P3 设备下拉选择与设备测试（系统设置页「音频与设备」）
- [x] P3 自动更新提示（只提示，不下载、不安装）
- [ ] 可选第三方说话人分离（默认关闭）

详细设计与决策记录见 [`docs/PLAN.md`](docs/PLAN.md)；各阶段范围与验收标准也记录在该文件中。

## 贡献

欢迎 Issue 与 PR。提交前请：

1. 只使用合成或脱敏素材，不提交真实会议录音、截图、API Key 或 `data/`。
2. 运行 `pytest`；涉及采集的改动请说明是否在真实 Windows 设备上验证。
3. 新的 AI 服务商请以协议适配器方式接入，不把密钥或供应商特有逻辑散落到管线中。

## 许可证

[MIT](LICENSE) © mrec contributors
