# 在 Linux 上部署 ASR / OCR 服务并接入 meeting-recorder

> 适用：meeting-recorder（mrec）自建内网 ASR 与 OCR 服务，替代云端 API，音频与截图不出内网。
> 版本：2026-12-30。
> 本文用示例地址 `10.0.0.10` 与示例网段 `10.0.0.0/24`、示例目录 `/opt/asr`、`/opt/ocr`，部署时替换成你的服务器地址与目录即可。

## 1. 总览

| 服务 | 实现 | 地址（示例） | 端口 | 目录 | systemd |
|---|---|---|---|---|---|
| ASR 语音转写 | FunASR `paraformer-zh` + `fsmn-vad` + `ct-punc` + `cam++`，FastAPI 适配层返回真实句级时间戳与说话人标签 | `http://10.0.0.10:8000/v1` | 8000 | `/opt/asr` | `asr-api.service` |
| OCR 文字识别 | RapidOCR（ONNX Runtime，CPU），OpenAI 兼容 `/v1/chat/completions`，返回文本 + 原图坐标 items | `http://10.0.0.10:8001/v1` | 8001 | `/opt/ocr` | `ocr-api.service` |
| mrec | 桌面端 + 本地控制台 `127.0.0.1:8765`，通过 `config.yaml` 的 `ai.asr` / `ai.ocr` 指向以上两个服务 | — | 8765 | mrec 安装目录 | 手动 / 托盘 |

两套服务都**只监听内网地址**，由主机防火墙仅放行管理网段（示例 `10.0.0.0/24`），API 无鉴权（`api_key` 任意填 `local` 即可，请求会带 `Authorization: Bearer ...`，服务端不校验）。

### 环境前提

- Linux x86_64，具备 Python 3.11（`python3.11` / `python3.11-pip`）。下文包管理命令以 dnf 系发行版为例（RHEL / Rocky / Alma / CentOS Stream 等；Debian/Ubuntu 换成 `apt install python3.11 python3.11-venv` 等价包）。
- 现代 x86_64 CPU（支持 AVX2）、≥ 8 核、≥ 8 GiB 可用内存、≥ 20 GiB 磁盘；纯 CPU 运行，无需 GPU。
- 安装阶段可访问 ModelScope、PyPI（或国内镜像 `mirrors.aliyun.com`）、`download.pytorch.org` 以及静态 ffmpeg 下载地址；运行阶段全离线。
- 不需要 Docker / conda；使用独立 venv，不污染系统 Python。
- 若与数据库或其他关键服务同机：所有部署内容与缓存放独立目录，用 systemd 的 `CPUQuota` / `MemoryHigh` / `MemoryMax` / `Nice` 做硬隔离，压测放在业务低峰。

## 2. 目录规划

```text
/opt/asr/                       # 总占用约 4.2G（含 torch/模型）
├── venv/                       # Python 3.11 虚拟环境（CPU 版 torch + FunASR）
├── bin/                        # 静态 ffmpeg / ffprobe（如用静态包安装）
├── modelscope_cache/           # 模型缓存（约 2.1G：paraformer-zh、fsmn-vad、ct-punc、cam++）
├── audio/                      # 样例/测试音频
├── output/                     # 冒烟输出归档
├── scripts/
│   ├── asr_api.py              # ASR 适配层（OpenAI 兼容，见附录 A）
│   └── requirements.lock       # pip freeze 结果
└── logs/

/opt/ocr/                       # 总占用约 0.5G
├── venv/                       # rapidocr-onnxruntime 等（模型随包内置）
├── scripts/
│   ├── ocr_api.py              # OCR 适配层（见附录 B）
│   └── requirements.lock
└── logs/ocr-api.log            # uvicorn 日志（unit 里 append）
```

## 3. 部署 ASR 服务（`/opt/asr`）

### 3.1 系统包与目录

```bash
mkdir -p /opt/asr/{bin,audio,output,scripts,logs,modelscope_cache}
chmod 700 /opt/asr /opt/asr/{audio,output,logs,modelscope_cache}
# dnf 系（RHEL/Rocky/Alma/CentOS Stream 8+ 等）：
dnf install -y python3.11 python3.11-pip
# Debian/Ubuntu：apt install -y python3.11 python3.11-venv
```

### 3.2 静态 ffmpeg（可选但推荐）

多数发行版官方源不带 ffmpeg，可用静态编译版（零依赖）：

```bash
cd /opt/asr/bin
curl -fL -o ffmpeg.tar.xz https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz
tar xf ffmpeg.tar.xz --strip-components=1 && rm -f ffmpeg.tar.xz
./ffmpeg -version | head -n 2
```

### 3.3 Python 环境与依赖

```bash
python3.11 -m venv /opt/asr/venv
source /opt/asr/venv/bin/activate && pip install -U pip

# CPU 版 torch，避免拉 CUDA 包
pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu
pip install -U funasr modelscope fastapi uvicorn python-multipart soundfile

pip freeze > /opt/asr/scripts/requirements.lock
```

参考版本（2026-12 实测）：`torch==2.16.0+cpu`、`torchaudio==2.11.1+cpu`、`funasr==1.5.0`、`modelscope==1.40.3`、`fastapi==0.170.4`、`uvicorn==0.58.0`、`python-multipart==0.0.37`、`soundfile==0.14.0`。
pip 慢时加 `-i https://mirrors.aliyun.com/pypi/simple/`。

### 3.4 预下载模型（ModelScope 缓存）

```bash
export MODELSCOPE_CACHE=/opt/asr/modelscope_cache
python - <<'EOF'
from funasr import AutoModel
AutoModel(model="paraformer-zh", vad_model="fsmn-vad", punc_model="ct-punc",
          spk_model="cam++", device="cpu", disable_update=True)
print("models ready")
EOF
du -sh /opt/asr/modelscope_cache   # 约 2.1G
```

### 3.5 安装适配层 `asr_api.py`

把附录 A 的代码写到 `/opt/asr/scripts/asr_api.py`（若改了目录，同步修改脚本里 `MODELSCOPE_CACHE` 与 ffprobe 的默认路径）。

为什么不直接用 `funasr-server`（实测 1.5.0）：它的 `_process_fallback` 调 `AutoModel.generate(input=..., batch_size=1)` 时既没传 `sentence_timestamp=True`，也没把 `spk_model` 挂到主 AutoModel，因此拿不到 `sentence_info`，只能按 80 字符均匀切分估算 `segments`（不是真实句级时间戳，`words=[]`），`spk=true` 的说话人标签也绑在假分段上。适配层显式传 `sentence_timestamp=True` 与 `return_spk_res=bool(spk)`：

- `spk=false`：走 `sentence_timestamp=True` 分支 → 真实标点句级时间戳，速度更快；
- `spk=true`：主 AutoModel 带 `spk_model="cam++"`，返回带 `spk` 的句级 `sentence_info`，映射为 `speaker: "SPK<k>"`。

### 3.6 systemd 常驻

写 `/etc/systemd/system/asr-api.service`（把 `10.0.0.10` 换成服务器 IP）：

```ini
[Unit]
Description=Local ASR API (FunASR paraformer)
After=network-online.target
Wants=network-online.target

[Service]
User=root
WorkingDirectory=/opt/asr
Environment=MODELSCOPE_CACHE=/opt/asr/modelscope_cache
Environment=OMP_NUM_THREADS=8
Environment=MKL_NUM_THREADS=8
Environment=OPENBLAS_NUM_THREADS=8
Environment=PATH=/opt/asr/bin:/opt/asr/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin
ExecStart=/opt/asr/venv/bin/uvicorn asr_api:app --host 10.0.0.10 --port 8000 --app-dir /opt/asr/scripts
Nice=10
CPUQuota=800%
MemoryHigh=6G
MemoryMax=8G
Restart=on-failure
RestartSec=5
LimitNOFILE=4096

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload && systemctl enable --now asr-api
systemctl status asr-api --no-pager
ss -ltnp | grep ':8000'
journalctl -u asr-api -n 50 --no-pager
```

冷启动（重启服务到 `/health` 返回 200）约 40–50 秒（加载模型）。模型常驻内存约 3.5–3.8 GiB，cgroup 硬上限 8G。

### 3.7 防火墙

```bash
# 示例：仅放行管理网段 10.0.0.0/24
firewall-cmd --permanent --add-rich-rule='rule family="ipv4" source address="10.0.0.0/24" port port="8000" protocol="tcp" accept'
firewall-cmd --reload
firewall-cmd --list-rich-rules
```

（若主机用 ufw / iptables / 安全组，做等价规则；不要全局 0.0.0.0/0 开放。）

### 3.8 接口契约

- `GET /health` → `{"status":"ok","device":"cpu","models_loaded":["paraformer"]}`
- `GET /v1/models` → 只列 `paraformer`（避免误调未下载模型）
- `POST /v1/audio/transcriptions`（multipart）：
  - `file`：音频（wav/flac/mp3/m4a…，服务端按后缀落临时文件交给 FunASR）
  - `model`：必须是 `paraformer`；其他值返回 **400**
  - `response_format`：`verbose_json`（默认）/ `text` / `json`
  - `language`：可选（当前按中文模型返回 `language: "zh"`）
  - `spk`：`true` 时返回说话人标签；默认 `false`
  - `verbose_json` 响应示例：
    ```json
    {"task":"transcribe","language":"zh","duration":4.523,
     "text":"欢迎使用语音转写服务。",
     "segments":[{"id":0,"start":1.07,"end":4.365,"text":"欢迎使用语音转写服务。","words":[],"speaker":"SPK0"}]}
    ```
    说明：`start`/`end` 为相对上传音频起点的**秒**（float）；`segments` 为真实句级边界（标点对齐，非 80 字符均分）；`speaker` 仅 `spk=true` 时出现在每个 segment 上，取值 `"SPK0"`、`"SPK1"`…（cam++ 聚类 id，0 起，同一次请求内一致）。空/静音音频返回 200 且 `segments: []`、`text: ""`。
  - 错误：空文件 400；非法 model / response_format 400；内部异常 500；临时文件 `finally` 删除。
- 并发：进程内用互斥锁串行执行 `generate`（避免 CPU 争抢与内存叠加），排队请求按到达顺序处理。

### 3.9 性能参考（8 线程 CPU）

- 4.5 秒短音频：无 spk 约 0.8s；`spk=true` 首次触发 cam++ 懒加载额外 +1–2s。
- 15 分钟整段（`spk=true`）：约 134s（RTF≈0.15），cgroup 峰值约 3.6 GiB。
- 1 小时整段（`spk=true`）：约 716s（RTF≈0.20），句级 segments 全带 `speaker`，未触发 8G OOM。
- 结论：配 `timeout_s=3600` 可覆盖 1 小时会议整段单请求；具体耗时随 CPU 型号与线程数变化，以实测为准。

## 4. 部署 OCR 服务（`/opt/ocr`）

### 4.1 环境与依赖

```bash
mkdir -p /opt/ocr/{scripts,logs}
python3.11 -m venv /opt/ocr/venv
source /opt/ocr/venv/bin/activate && pip install -U pip
pip install fastapi uvicorn pillow numpy opencv-python onnxruntime rapidocr-onnxruntime
pip freeze > /opt/ocr/scripts/requirements.lock
```

参考版本：`rapidocr-onnxruntime==1.4.4`、`onnxruntime==1.32.0`、`opencv-python==5.1.0.95`、`pillow==13.0.0`、`numpy==2.4.6`、`fastapi==0.170.4`、`uvicorn==0.58.0`。检测/识别/方向模型随 `rapidocr-onnxruntime` 包内置（`ch_PP-OCRv4_det_infer.onnx`、`ch_PP-OCRv4_rec_infer.onnx` 等），无需单独下载。

### 4.2 安装适配层 `ocr_api.py`

把附录 B 的代码写到 `/opt/ocr/scripts/ocr_api.py`。

要点：
- 启动时加载 RapidOCR 并用合成图预热，避免首个真实请求承担 ONNX 初始化开销；
- 请求体与解码后图片各有 10MB 上限；超过返回 413；`Image.MAX_IMAGE_PIXELS=50_000_000`；
- `OCR_MAX_IMAGE_SIDE`：长边上限，`0` 表示不缩放（全分辨率），`1600` 时超过长边 1600 的图会 LANCZOS 缩小、坐标按比例换算回原图像素；
- `OCR_THREADS`：ONNX Runtime 线程数；并发用 `BoundedSemaphore(4)` 限流；
- 返回给调用方的 `content` 是 **JSON 字符串**：`{"text": "...\n...", "size": [W, H], "items": [{"text": "...", "box": [x, y, w, h], "score": 0.98}, ...]}`，其中 `box` 为**原图像素坐标**，items 按阅读顺序（行聚类后逐行从左到右）排序。

### 4.3 systemd 常驻

写 `/etc/systemd/system/ocr-api.service`（把 `10.0.0.10` 换成服务器 IP；确保 `/opt/ocr/logs` 存在）：

```ini
[Unit]
Description=Local OCR API (RapidOCR)
After=network-online.target
Wants=network-online.target

[Service]
User=root
WorkingDirectory=/opt/ocr
Environment=OMP_NUM_THREADS=6
Environment=OPENBLAS_NUM_THREADS=6
Environment=MKL_NUM_THREADS=6
Environment=OCR_THREADS=6
Environment=OCR_MAX_IMAGE_SIDE=1600
Environment=PATH=/opt/ocr/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin
ExecStart=/opt/ocr/venv/bin/uvicorn ocr_api:app --host 10.0.0.10 --port 8001 --app-dir /opt/ocr/scripts
Nice=10
CPUQuota=600%
MemoryHigh=1.5G
MemoryMax=2G
Restart=always
RestartSec=5
LimitNOFILE=4096
StandardOutput=append:/opt/ocr/logs/ocr-api.log
StandardError=append:/opt/ocr/logs/ocr-api.log

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload && systemctl enable --now ocr-api
systemctl status ocr-api --no-pager
ss -ltnp | grep ':8001'
tail -n 30 /opt/ocr/logs/ocr-api.log
```

### 4.4 防火墙

```bash
firewall-cmd --permanent --add-rich-rule='rule family="ipv4" source address="10.0.0.0/24" port port="8001" protocol="tcp" accept'
firewall-cmd --reload
firewall-cmd --list-rich-rules
```

### 4.5 接口契约

- `GET /health` → `{"status":"ok","engine":"rapidocr"}`
- `GET /v1/models` → `{"object":"list","data":[{"id":"rapidocr","object":"model"}]}`
- `POST /v1/chat/completions`（JSON，OpenAI Chat Completions 子集）：
  - 请求：`{"model":"rapidocr","messages":[{"role":"user","content":[{"type":"text","text":"..."},{"type":"image_url","image_url":{"url":"data:image/jpeg;base64,..."}}]}]}`
  - **带图**：返回标准 `chat.completion`，`choices[0].message.content` 是上述 JSON 文本（`text` / `size` / `items`）；
  - **纯文本**（无图片块）：`choices[0].message.content == "OK"`（可用于连接测试）；无 user message 或非法图片返回 400；
  - 只接受 base64 data URL（`data:image/...;base64,...`），不支持 http 图片 URL；
  - 请求体 >10MB 或解码图 >10MB → 413（`{"error":{"message":...,"type":"invalid_request_error","code":413}}`）。
- 性能参考：1080p 帧在 `OCR_MAX_IMAGE_SIDE=1600`、6 线程下约 1.7–2.8s/帧（1280 时 1.35–1.85s 但识别字数少 15–31%）；并发上限 4。

## 5. 在 meeting-recorder 里配置

编辑 mrec 安装目录下的 `config.yaml`（或控制台「系统设置」页填写并保存；直接改文件需重启 mrec 生效）：

```yaml
# 顶层：默认直连；不要填代理（mrec 默认不读取系统/环境代理）
proxy: ""

ai:
  asr:
    provider: funasr_local
    protocol: openai              # OpenAI 兼容 /audio/transcriptions（发 response_format=verbose_json）
    base_url: http://10.0.0.10:8000/v1
    api_key: local                # 任意非空字符串；服务端不校验
    model: paraformer             # 必须；服务端只接受 paraformer
    chunk_minutes: 8              # 双轨 sys/mic 切片长度（分钟）
    concurrency: 4
    language: zh
    timeout_s: 3600               # 开启 diarize_mixed 时自动按 3600 生效
    max_retries: 2
    diarize_mixed: true           # mixed 单轨整段单请求 + cam++ 说话人分离
    diarize_max_minutes: 120      # mixed 整段上限；超出回退分片且不标 spk
  ocr:
    provider: selfhost_rapidocr
    protocol: openai              # OpenAI 兼容 /chat/completions（多模态图文消息）
    base_url: http://10.0.0.10:8001/v1
    api_key: local
    model: rapidocr
    timeout_s: 90
    max_retries: 2
  vision:
    # 没有多模态模型时关闭视觉理解；字段仍保留占位
    only_for: none
  llm: {}                         # 纪要模型照旧配置（可用任意 OpenAI 兼容服务）
```

要点与语义：

- **ASR 协议**：`protocol: openai` 走 `/v1/audio/transcriptions`（multipart：`file`、`model`、`response_format=verbose_json`、可选 `language`/`prompt`、`spk=true`）；不要用 `minimax_asr`。`base_url` 末尾带 `/v1` 时 mrec 直接拼 `/audio/transcriptions`，不带则自动补 `/v1`。
- **`diarize_mixed`**：只影响导入视频的 `mixed` 单轨。开启后不按 `chunk_minutes` 切片，把整条 `mixed.flac` 一次提交并带 `spk=true`，响应 `speaker: "SPK<k>"` 映射为报告里的「说话人 1/2/…」；同时后端/前端把有效 `timeout_s` 归一为 **3600**（忽略更小配置值；连接测试仍限 ≤30s）。
- **双轨录制**（系统声 `sys` + 麦克风 `mic`）：始终按 `chunk_minutes` 分片、不传 `spk`，标签固定为「对方 / 我」；服务端返回的 `speaker` 被忽略。
- **超长 mixed**：`duration > diarize_max_minutes`（默认 120 分钟）时记录警告并回退分片、不标 `spk`（显示「未知说话人」），不虚标。
- **OCR 协议**：`protocol: openai` 发 Chat Completions（带 `data:image/...;base64` 图块）；响应若 `content` 是 JSON 且含 `text`（可带 `size`/`items`）则解析出文本与坐标布局（报告 HTML 在截图下方以定位版式呈现，MD/DOCX/PDF 为文字版式；旧纯文本格式仍兼容）；缓存键含 `OCR_PROMPT_VERSION`（当前 `ocr-v2`，改提示词/结构调整后递增可让旧缓存重跑）。
- **`vision.only_for: none`**：不启用视觉理解（OCR 是文字识别，与视觉理解角色独立）。
- **代理**：mrec 默认 `proxy: ""` 即直连内网服务，不读系统/环境代理；如需访问外网模型再填 `proxy: http://<host>:<port>`。

修改后重启 mrec 服务（或托盘退出重开）使配置生效；控制台「系统设置」里的字段与 `config.yaml` 一一对应。

## 6. 部署与联通性验证

### 6.1 服务端自检

```bash
# 以下 10.0.0.10 为示例地址，替换成你的服务器 IP
curl -sS http://10.0.0.10:8000/health
curl -sS http://10.0.0.10:8000/v1/models
curl -sS http://10.0.0.10:8000/v1/audio/transcriptions \
  -F file=@/opt/asr/audio/sample.wav -F model=paraformer \
  -F response_format=verbose_json -F spk=true
# 期望：segments 为句级边界（start/end 秒），每段带 speaker="SPK0"...

# OCR（纯文本探针）
curl -sS http://10.0.0.10:8001/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"rapidocr","messages":[{"role":"user","content":"ping"}]}'
# 期望：choices[0].message.content == "OK"
```

带图 OCR（在任意能访问 OCR 服务的机器执行）：

```bash
python - <<'PY'
import base64, json, urllib.request
b64 = base64.b64encode(open("frame.jpg", "rb").read()).decode()
payload = {"model": "rapidocr", "messages": [{"role": "user", "content": [
    {"type": "text", "text": "OCR"},
    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}]}]}
req = urllib.request.Request("http://10.0.0.10:8001/v1/chat/completions",
                             data=json.dumps(payload).encode(),
                             headers={"Content-Type": "application/json"})
content = json.loads(urllib.request.urlopen(req).read())["choices"][0]["message"]["content"]
print(json.loads(content)["text"])
PY
```

### 6.2 从 mrec 主机验证

```powershell
# 防火墙放行后应能从管理网段直达
curl.exe -sS http://10.0.0.10:8000/health
curl.exe -sS http://10.0.0.10:8001/health
# mrec 自带的连接测试（mrec 服务在 127.0.0.1:8765 时）
curl.exe -sS -X POST http://127.0.0.1:8765/api/config/test -H "Content-Type: application/json" -d '{"role":"asr"}'
curl.exe -sS -X POST http://127.0.0.1:8765/api/config/test -H "Content-Type: application/json" -d '{"role":"ocr"}'
```

在控制台「系统设置」里分别对 ASR / OCR 点「测试连接」也应成功；随后跑一次真实会议（双轨录制）确认报告有逐字稿（我/对方），导入一段多人单轨视频确认报告出现「说话人 1/2…」。

### 6.3 验收清单

- [ ] `asr-api`、`ocr-api` 均 active/enabled；`ss -ltnp` 只监听服务器内网 IP 的 8000/8001
- [ ] 防火墙仅放行管理网段访问 8000/8001
- [ ] ASR：`verbose_json` 返回真实句级 `segments`（非 80 字符均分），`spk=true` 每段带 `speaker`
- [ ] OCR：带图返回 `text` + `size` + `items`（原图坐标），纯文本返回 `OK`
- [ ] mrec 配置的 `timeout_s` 生效为 3600（`diarize_mixed=true` 时自动归一）
- [ ] 本机 mrec 服务 `127.0.0.1:8765` 可访问，系统设置测试连接通过

## 7. 运维

- 状态/日志：`systemctl status asr-api ocr-api --no-pager`；`journalctl -u asr-api -f`；OCR 日志在 `/opt/ocr/logs/ocr-api.log`。
- 重启（如改脚本/改 unit）：`systemctl daemon-reload && systemctl restart asr-api ocr-api`；ASR 冷加载约 40–50s，期间请求会失败，建议低峰操作。
- 资源调优：
  - ASR：`OMP/MKL/OPENBLAS_NUM_THREADS=8`、`CPUQuota=800%`、`MemoryMax=8G`；长音频整段单请求占内存随音频略增。
  - OCR：`OCR_THREADS`（参考 6）、`OCR_MAX_IMAGE_SIDE`（参考 1600，`0`=全分辨率更准但更慢）、`CPUQuota=600%`、`MemoryMax=2G`。
- 备份/回滚：
  - 脚本与 unit 自行留备份（如 `ocr_api.py.bak-*`、`asr-api.service.*.bak`）；
  - 模型缓存 `/opt/asr/modelscope_cache` 可整体拷走复用；
  - 升级前先保存旧脚本和 unit，出问题拷回后 `daemon-reload && restart`。
- 与同机其他服务共存：任何压测/批处理放低峰；`CPUQuota`/`MemoryMax` 是硬闸；系统负载异常立即 `systemctl stop` 对应服务排查。

## 8. 故障排查

| 现象 | 排查 |
|---|---|
| 从其他机器 `Connection refused` / 超时 | 源地址是否在放行网段？`firewall-cmd --list-rich-rules`；`ss -ltnp` 是否绑定在服务器内网 IP |
| ASR 返回 400 `Unsupported model` | 必须传 `model=paraformer` |
| ASR 返回 500 | `journalctl -u asr-api -n 100`；多为音频格式无法解码或模型加载异常 |
| ASR 冷启动第一次很慢/失败 | 服务刚重启需 ~45s 模型加载；等 `/health` 200 再请求 |
| mrec 报 AI 超时 | `diarize_mixed=true` 时确认 `timeout_s=3600` 已自动生效；超 120 分钟 mixed 会回退分片；检查网络到 ASR 端口 |
| mrec 报代理/连接错误 | `config.yaml` 顶层 `proxy` 应为 `""`（直连内网）；填了不可用代理时所有请求都会失败 |
| OCR 413 | 请求体/解码图 >10MB，或截图过大；压缩截图或调小 `OCR_MAX_IMAGE_SIDE` |
| OCR 返回 400 `image url must be a base64 data URL` | 只接受 `data:image/...;base64,...` |
| SELinux 拦截（RHEL 系） | `getenforce`；修权限后 `restorecon -R /opt/...` |
| 端口被占 | `ss -ltnp \| grep -E '8000|8001'`；停止冲突旧进程 |

## 9. 安全与许可提示

- 两个服务无鉴权、走明文 HTTP：**只允许内网/管理网段**（防火墙限制来源），不要暴露到公网或非信任网段。
- 音频/截图属于敏感会议内容：临时文件用完即删（ASR `finally unlink`，OCR 内存处理不上传外网）；冒烟输出目录注意清理或设为 700。
- 第三方组件许可以上游为准：FunASR（MIT）、paraformer-zh / fsmn-vad / ct-punc / cam++（ModelScope 对应模型许可，商用/再分发前自查）、RapidOCR / rapidocr-onnxruntime（Apache-2.0，模型为 PP-OCRv4 系列）。

---

## 附录 A：`/opt/asr/scripts/asr_api.py`

```python
"""OpenAI-compatible ASR adapter for FunASR paraformer (real sentence timestamps + cam++ speaker)."""
import asyncio
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from contextlib import asynccontextmanager

os.environ.setdefault("MODELSCOPE_CACHE", "/opt/asr/modelscope_cache")

import soundfile as sf  # noqa: E402
from fastapi import FastAPI, File, Form, UploadFile  # noqa: E402
from fastapi.responses import JSONResponse, PlainTextResponse  # noqa: E402

logger = logging.getLogger("asr_api")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

MODEL_ID = "paraformer"
_model = None
_generate_lock = threading.Lock()


def _load_model():
    from funasr import AutoModel

    t0 = time.time()
    model = AutoModel(
        model="paraformer-zh",
        vad_model="fsmn-vad",
        punc_model="ct-punc",
        spk_model="cam++",
        device="cpu",
        disable_update=True,
    )
    logger.info("funasr model loaded in %.1fs (cache=%s)", time.time() - t0, os.environ.get("MODELSCOPE_CACHE"))
    return model


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _model
    _model = await asyncio.to_thread(_load_model)
    yield
    _model = None


app = FastAPI(title="mrec ASR API", lifespan=lifespan)


def _probe_duration(path: str) -> float:
    """Best-effort audio duration in seconds; falls back to 0.0."""
    try:
        info = sf.info(path)
        if info.frames and info.samplerate:
            return float(info.frames) / float(info.samplerate)
    except Exception:
        pass
    try:
        import torchaudio

        info = torchaudio.info(path)
        if info.num_frames and info.sample_rate:
            return float(info.num_frames) / float(info.sample_rate)
    except Exception:
        pass
    ffprobe = shutil.which("ffprobe") or "/opt/asr/bin/ffprobe"
    try:
        out = subprocess.check_output(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path],
            stderr=subprocess.DEVNULL,
            timeout=30,
            text=True,
        ).strip()
        return float(out)
    except Exception:
        return 0.0


def _suffix_for(filename: str | None) -> str:
    suffix = os.path.splitext(filename or "")[1].lower()
    if re.fullmatch(r"\.[a-z0-9]{1,5}", suffix):
        return suffix
    return ".wav"


def _generate(tmp_path: str, spk: bool):
    with _generate_lock:
        return _model.generate(
            input=tmp_path,
            batch_size_s=300,
            sentence_timestamp=True,
            return_spk_res=bool(spk),
        )


def _build_result(raw_output, duration: float, spk: bool) -> dict:
    res = raw_output[0] if isinstance(raw_output, list) and raw_output else {}
    if not isinstance(res, dict):
        res = {}
    sentence_info = res.get("sentence_info") or []
    segments = []
    for seg in sentence_info:
        if not isinstance(seg, dict):
            continue
        text = str(seg.get("text", "") or "").strip()
        if not text:
            continue
        try:
            start = round(float(seg.get("start", 0)) / 1000.0, 3)
        except (TypeError, ValueError):
            start = 0.0
        try:
            end = round(float(seg.get("end", 0)) / 1000.0, 3)
        except (TypeError, ValueError):
            end = start
        item = {"id": len(segments), "start": start, "end": end, "text": text, "words": []}
        if spk:
            try:
                spk_id = int(seg.get("spk", 0))
            except (TypeError, ValueError):
                spk_id = 0
            item["speaker"] = f"SPK{spk_id}"
        segments.append(item)

    text = str(res.get("text", "") or "").strip()
    if not text and segments:
        text = "".join(s["text"] for s in segments)
    if not segments and text:
        # Defensive fallback: never fabricate timestamps, keep text with no segments.
        segments = []

    if duration <= 0.0 and segments:
        duration = segments[-1]["end"]

    return {
        "task": "transcribe",
        "language": "zh",
        "duration": round(float(duration), 3),
        "text": text,
        "segments": segments,
    }


@app.get("/health")
async def health():
    return {"status": "ok", "device": "cpu", "models_loaded": [MODEL_ID]}


@app.get("/v1/models")
async def list_models():
    return {"object": "list", "data": [{"id": MODEL_ID, "object": "model"}]}


@app.post("/v1/audio/transcriptions")
async def transcriptions(
    file: UploadFile = File(...),
    model: str = Form(MODEL_ID),
    response_format: str = Form("verbose_json"),
    language: str | None = Form(None),
    spk: bool = Form(False),
):
    if model != MODEL_ID:
        return JSONResponse(status_code=400, content={"detail": f"Unsupported model '{model}'; only '{MODEL_ID}' is available"})
    if response_format not in ("verbose_json", "text", "json"):
        return JSONResponse(status_code=400, content={"detail": "Unsupported response_format; use verbose_json, text or json"})

    suffix = _suffix_for(file.filename)
    fd, tmp_path = tempfile.mkstemp(prefix="asr_upload_", suffix=suffix)
    os.close(fd)
    try:
        total = 0
        with open(tmp_path, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                total += len(chunk)
        if total == 0:
            return JSONResponse(status_code=400, content={"detail": "Empty audio file"})

        t0 = time.time()
        try:
            duration = await asyncio.to_thread(_probe_duration, tmp_path)
            raw_output = await asyncio.to_thread(_generate, tmp_path, bool(spk))
            result = _build_result(raw_output, duration, bool(spk))
        except Exception as exc:
            logger.error("transcription failed: %s\n%s", exc, traceback.format_exc())
            return JSONResponse(status_code=500, content={"detail": f"Transcription failed: {type(exc).__name__}: {str(exc)[:200]}"})

        elapsed = time.time() - t0
        logger.info(
            "transcribed bytes=%d duration=%.2fs elapsed=%.2fs rtf=%.3f spk=%s segments=%d",
            total, result["duration"], elapsed, elapsed / result["duration"] if result["duration"] else 0.0, bool(spk), len(result["segments"]),
        )

        if response_format == "text":
            return PlainTextResponse(result["text"], media_type="text/plain; charset=utf-8")
        if response_format == "json":
            return {"text": result["text"]}
        return result
    finally:
        try:
            await file.close()
        except Exception:
            pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
```

## 附录 B：`/opt/ocr/scripts/ocr_api.py`

```python
"""OpenAI-compatible OCR adapter for RapidOCR (CPU, self-hosted)."""
import asyncio
import base64
import binascii
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import Body, FastAPI, Request
from fastapi.responses import JSONResponse
from PIL import Image, UnidentifiedImageError

logger = logging.getLogger("ocr_api")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

MODEL_ID = "rapidocr"
MAX_REQUEST_BYTES = 10 * 1024 * 1024
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_CONCURRENCY = 4
# Longest-image-side cap: 0 disables downscaling (full resolution).
MAX_IMAGE_SIDE = int(os.environ.get("OCR_MAX_IMAGE_SIDE", "1280"))
OCR_THREADS = max(1, int(os.environ.get("OCR_THREADS", "4")))
DET_BOX_THRESH = 0.65

Image.MAX_IMAGE_PIXELS = 50_000_000

_engine = None
_sem = threading.BoundedSemaphore(MAX_CONCURRENCY)
_DATA_URL_RE = re.compile(r"^data:image/[A-Za-z0-9.+-]+;base64,(?P<data>.*)$", re.DOTALL)


class ImageTooLarge(Exception):
    pass


def _load_engine():
    from rapidocr_onnxruntime import RapidOCR

    t0 = time.time()
    engine = RapidOCR(
        intra_op_num_threads=OCR_THREADS,
        inter_op_num_threads=1,
        use_cls=False,
        rec_batch_num=4,
        det_limit_type="max",
        det_limit_side_len=736,
        det_box_thresh=DET_BOX_THRESH,
    )
    # Warm up detection and recognition ONNX sessions at full input size so the
    # first real request does not pay one-time allocation cost.
    import cv2
    import numpy as np

    warm_w, warm_h = (1920, 1080) if MAX_IMAGE_SIDE <= 0 else (1280, 720)
    warm = np.full((warm_h, warm_w, 3), 255, dtype=np.uint8)
    for row in range(8):
        cv2.putText(
            warm,
            "Meeting OCR warmup line 1234567890 abcdefghij",
            (40, 80 + row * 70),
            cv2.FONT_HERSHEY_SIMPLEX,
            1.6,
            (0, 0, 0),
            4,
            cv2.LINE_AA,
        )
    engine(Image.fromarray(warm))
    logger.info("rapidocr engine loaded in %.2fs", time.time() - t0)
    return engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _engine
    _engine = await asyncio.to_thread(_load_engine)
    yield
    _engine = None


app = FastAPI(title="mrec OCR API", lifespan=lifespan)


@app.middleware("http")
async def limit_request_body(request: Request, call_next):
    if request.method == "POST" and request.url.path == "/v1/chat/completions":
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > MAX_REQUEST_BYTES:
            return _error(413, "request body exceeds 10MB")
        chunks = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_REQUEST_BYTES:
                return _error(413, "request body exceeds 10MB")
            chunks.append(chunk)
        request._body = b"".join(chunks)
    return await call_next(request)


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": "invalid_request_error", "code": status}},
    )


def _completion(payload: dict, content: str) -> JSONResponse:
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        model = MODEL_ID
    return JSONResponse(
        content={
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
    )


def _extract_image_url(messages):
    user_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "user"]
    if not user_messages:
        return None, "no user message"
    content = user_messages[-1].get("content")
    if isinstance(content, str):
        return None, None
    if not isinstance(content, list):
        return None, "invalid user message content"
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "image_url":
            continue
        image_url = block.get("image_url")
        if isinstance(image_url, dict):
            url = image_url.get("url")
        elif isinstance(image_url, str):
            url = image_url
        else:
            url = None
        if not isinstance(url, str) or not url.strip():
            return None, "image_url block missing url"
        return url.strip(), None
    return None, None


def _decode_image(url: str):
    match = _DATA_URL_RE.match(url)
    if not match:
        raise ValueError("image url must be a base64 data URL (data:image/...;base64,...)")
    b64 = "".join(match.group("data").split())
    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("invalid base64 image data")
    if not raw:
        raise ValueError("empty image data")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ImageTooLarge()
    try:
        image = Image.open(io.BytesIO(raw))
        image.load()
        image = image.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError(f"invalid image data: {exc}")
    orig_w, orig_h = image.size
    if MAX_IMAGE_SIDE > 0 and max(image.size) > MAX_IMAGE_SIDE:
        ratio = MAX_IMAGE_SIDE / float(max(image.size))
        new_size = (max(1, round(image.width * ratio)), max(1, round(image.height * ratio)))
        image = image.resize(new_size, Image.LANCZOS)
    scale_x = orig_w / float(image.width)
    scale_y = orig_h / float(image.height)
    return image, len(raw), (orig_w, orig_h), (scale_x, scale_y)


def _build_ocr_output(result, orig_size, scale_x, scale_y):
    """Convert RapidOCR entries into reading-order items in original-image pixels."""
    if not result:
        return "", []
    orig_w, orig_h = orig_size
    raw_items = []
    for entry in result:
        if not entry or len(entry) < 2:
            continue
        box, text = entry[0], entry[1]
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
        except (TypeError, ValueError, IndexError):
            continue
        score = entry[2] if len(entry) > 2 else 0.0
        try:
            score = float(score)
        except (TypeError, ValueError):
            score = 0.0
        x0 = max(0.0, min(float(orig_w), min(xs) * scale_x))
        y0 = max(0.0, min(float(orig_h), min(ys) * scale_y))
        x1 = max(0.0, min(float(orig_w), max(xs) * scale_x))
        y1 = max(0.0, min(float(orig_h), max(ys) * scale_y))
        w = x1 - x0
        h = y1 - y0
        if w <= 0 or h <= 0:
            continue
        raw_items.append(
            {
                "text": text.strip(),
                "x": x0,
                "y": y0,
                "w": w,
                "h": h,
                "score": score,
                "y_center": (y0 + y1) / 2.0,
            }
        )
    lines = []
    for item in sorted(raw_items, key=lambda it: (it["y_center"], it["x"])):
        target = None
        for line in lines:
            tolerance = max(8.0, 0.5 * max(item["h"], line["h"]))
            if abs(item["y_center"] - line["y"]) <= tolerance:
                target = line
                break
        if target is None:
            lines.append({"y": item["y_center"], "h": item["h"], "items": [item]})
        else:
            target["items"].append(item)
            target["y"] = sum(x["y_center"] for x in target["items"]) / len(target["items"])
            target["h"] = max(target["h"], item["h"])
    lines.sort(key=lambda line: line["y"])
    ordered = []
    for line in lines:
        for item in sorted(line["items"], key=lambda it: it["x"]):
            ordered.append(item)
    items = [
        {
            "text": it["text"],
            "box": [round(it["x"], 2), round(it["y"], 2), round(it["w"], 2), round(it["h"], 2)],
            "score": it["score"],
        }
        for it in ordered
    ]
    text = "\n".join(it["text"] for it in items)
    return text, items


@app.get("/health")
def health():
    return {"status": "ok", "engine": "rapidocr"}


@app.get("/v1/models")
def models():
    return {"object": "list", "data": [{"id": MODEL_ID, "object": "model"}]}


@app.post("/v1/chat/completions")
def chat_completions(payload: dict = Body(...)):
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return _error(400, "messages must be a list")
    url, err = _extract_image_url(messages)
    if err:
        return _error(400, err)
    if url is None:
        return _completion(payload, "OK")
    try:
        image, nbytes, orig_size, (scale_x, scale_y) = _decode_image(url)
    except ImageTooLarge:
        return _error(413, "decoded image exceeds 10MB")
    except ValueError as exc:
        return _error(400, str(exc))

    t0 = time.time()
    with _sem:
        result, _ = _engine(image)
    elapsed = time.time() - t0
    text, items = _build_ocr_output(result, orig_size, scale_x, scale_y)
    logger.info(
        "ocr bytes=%d chars=%d items=%d size=%dx%d elapsed=%.3fs",
        nbytes,
        len(text),
        len(items),
        orig_size[0],
        orig_size[1],
        elapsed,
    )
    content = json.dumps(
        {"text": text, "size": [orig_size[0], orig_size[1]], "items": items},
        ensure_ascii=False,
    )
    return _completion(payload, content)
```
