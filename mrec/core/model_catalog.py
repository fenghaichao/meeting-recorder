"""中国主流 AI 服务商与模型目录。

目录按「角色 → 服务商 → 模型档位」组织，供配置页下拉选择使用：

* 每个服务商给出官方端点、密钥环境变量与文档地址；
* 每个角色给出该服务商可用的模型列表，并标注档位（entry/standard/flagship）；
* ``entry`` 是最低档（成本最低）的模型，配置页在切换服务商时自动选中它。

说明：端点与模型 ID 依据 2026-12 可查的官方文档整理。服务商可能调整模型名
或协议，上线前请在配置页点「测试连接」确认；标记为 ``verified=False`` 的条目
表示官方文档尚未逐条核实，仅在同档位没有已核实条目时才会被自动选中。
"""

from __future__ import annotations

from typing import Any

ROLES: tuple[str, ...] = ("asr", "ocr", "vision", "llm")

ROLE_LABELS: dict[str, str] = {
    "asr": "语音转写",
    "ocr": "文字识别",
    "vision": "视觉理解",
    "llm": "纪要生成",
}

TIER_LABELS: dict[str, str] = {
    "entry": "最低档（成本最低）",
    "standard": "标准档",
    "flagship": "旗舰档",
}

# 档位优先级：数字越小越「低档」，自动选中时取最小值。
TIER_ORDER: dict[str, int] = {"entry": 0, "standard": 1, "flagship": 2}

# 自定义（OpenAI 兼容）伪服务商：前端提供手填端点与模型的入口。
CUSTOM_PROVIDER_ID = "custom"


def _model(
    model_id: str,
    tier: str,
    note: str = "",
    verified: bool = True,
) -> dict[str, Any]:
    return {"id": model_id, "tier": tier, "note": note, "verified": verified}


PROVIDERS: list[dict[str, Any]] = [
    {
        "id": "minimax_cn",
        "label": "MiniMax（国内站）",
        "base_url": "https://api.minimax.cn/v1",
        "api_key_env": "MINIMAX_API_KEY",
        "docs_url": "https://platform.minimaxi.com/document/Models",
        "region": "中国",
        "roles": {
            "asr": {
                "protocol": "minimax_asr",
                "note": "MiniMax 原生 /v1/speech_to_text（multipart），不是 OpenAI 的 /audio/transcriptions。",
                "models": [
                    _model("asr-1.0", "entry", "MiniMax 官方转写模型，仅此一个 ASR 模型。"),
                ],
            },
            "ocr": {
                "protocol": "openai",
                "note": "多模态对话模型，输入图片走 image_url（URL 或 base64 ≤10MB）。",
                "models": [
                    _model("MiniMax-M3.1-Flash", "entry", "原生多模态、1M 上下文，适合大批量截图。"),
                    _model("MiniMax-M4", "standard", "新一代通用模型。"),
                    _model("MiniMax-M4-Highspeed", "flagship", "与 M4 同效果，输出快 2~3 倍，仅按量付费开放。"),
                ],
            },
            "vision": {
                "protocol": "openai",
                "note": "与 OCR 共用多模态模型。",
                "models": [
                    _model("MiniMax-M3.1-Flash", "entry", "原生多模态、1M 上下文。"),
                    _model("MiniMax-M4", "standard", "新一代通用模型。"),
                    _model("MiniMax-M4-Highspeed", "flagship", "同效果高速版。"),
                ],
            },
            "llm": {
                "protocol": "openai",
                "note": "思考模式只能开启；适配器不会向 MiniMax-M3.1-Flash 发送 temperature/top_p。",
                "models": [
                    _model("MiniMax-M3.1-Flash", "entry", "性价比档，纪要生成默认即可。"),
                    _model("MiniMax-M4", "standard", "新一代通用模型。"),
                    _model("MiniMax-M4-Highspeed", "flagship", "同效果高速版。"),
                ],
            },
        },
        "notes": "国内站域名 api.minimax.cn；海外站 api.minimax.io 需单独配置。",
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com",
        "api_key_env": "DEEPSEEK_API_KEY",
        "docs_url": "https://api-docs.deepseek.com/zh-cn/",
        "region": "中国",
        "roles": {
            "ocr": {
                "protocol": "openai",
                "note": "图像理解仅在非思考模式下支持；旧的 deepseek-chat/deepseek-reasoner 已下线。",
                "models": [
                    _model("deepseek-flash", "entry", "V4.1 Flash，原生多模态，最低档。"),
                    _model("deepseek-v4-pro", "flagship", "旗舰模型，复杂长文更稳。"),
                ],
            },
            "vision": {
                "protocol": "openai",
                "note": "图像理解仅在非思考模式下支持。",
                "models": [
                    _model("deepseek-flash", "entry", "V4.1 Flash，原生多模态。"),
                    _model("deepseek-v4-pro", "flagship", "旗舰模型。"),
                ],
            },
            "llm": {
                "protocol": "openai",
                "note": "deepseek-flash 速度快、费用低，适合长会议纪要。",
                "models": [
                    _model("deepseek-flash", "entry", "V4.1 Flash，最低档。"),
                    _model("deepseek-v4-pro", "flagship", "旗舰模型。"),
                ],
            },
        },
        "notes": "DeepSeek 的 ASR/OCR 是独立应用 API，不走 OpenAI 兼容路径，本项目暂不支持。",
    },
    {
        "id": "moonshot",
        "label": "Kimi（月之暗面）",
        "base_url": "https://api.moonshot.cn/v1",
        "api_key_env": "MOONSHOT_API_KEY",
        "docs_url": "https://platform.kimi.com/docs/guide/kimi-k3-1-pro-quickstart",
        "region": "中国",
        "roles": {
            "ocr": {
                "protocol": "openai",
                "note": "图片只接受 base64 或文件 ID，不接受 URL；SVG 不能作为图片输入。",
                "models": [
                    _model("kimi-k3", "entry", "上一代旗舰，2.8 万亿参数开源、1M 上下文。"),
                    _model("kimi-k3.1-pro-highspeed", "standard", "K3.1 高速版。"),
                    _model("kimi-k3.1-pro", "flagship", "K3.1 旗舰，3 万亿参数、1M 上下文。"),
                ],
            },
            "vision": {
                "protocol": "openai",
                "note": "图片只接受 base64 或文件 ID。",
                "models": [
                    _model("kimi-k3", "entry", "上一代旗舰。"),
                    _model("kimi-k3.1-pro-highspeed", "standard", "K3.1 高速版。"),
                    _model("kimi-k3.1-pro", "flagship", "K3.1 旗舰。"),
                ],
            },
            "llm": {
                "protocol": "openai",
                "note": "长上下文，适合整场逐字稿总结。",
                "models": [
                    _model("kimi-k3", "entry", "上一代旗舰。"),
                    _model("kimi-k3.1-pro-highspeed", "standard", "K3.1 高速版。"),
                    _model("kimi-k3.1-pro", "flagship", "K3.1 旗舰。"),
                ],
            },
        },
        "notes": "Kimi 无 ASR 能力，也没有明显的低价档；K2 系列与 moonshot-v1-* 已下线。",
    },
    {
        "id": "dashscope",
        "label": "阿里云百炼（通义千问）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_key_env": "DASHSCOPE_API_KEY",
        "docs_url": "https://help.aliyun.com/zh/model-studio/models",
        "region": "中国",
        "roles": {
            "asr": {
                "protocol": "openai",
                "note": "阿里云 ASR 的 OpenAI 兼容转写端点尚未逐条核实，如失败请改用自定义模式。",
                "models": [
                    _model("qwen-audio-3.1-asr-flash", "entry", "非实时转写，单段 ≤5 分钟。", verified=False),
                    _model("qwen-audio-3.1-asr-flash-filetrans", "standard", "异步长录音转写。", verified=False),
                ],
            },
            "ocr": {
                "protocol": "openai",
                "note": "另有独立的 Qwen-OCR 文档解析 API，不走对话协议。",
                "models": [
                    _model("qwen3.8-flash", "entry", "成本优先档。"),
                    _model("qwen3.7-plus", "standard", "均衡档。"),
                    _model("qwen4-max", "flagship", "效果优先档。"),
                    _model("qwen3-vl-plus", "flagship", "视觉语言模型。"),
                ],
            },
            "vision": {
                "protocol": "openai",
                "note": "图片走 OpenAI 兼容的 image_url（URL 或 base64 均可）。",
                "models": [
                    _model("qwen3.8-omni-flash", "entry", "全模态，最低档。"),
                    _model("qwen3-vl-plus", "standard", "视觉语言模型。"),
                    _model("qwen4-max", "flagship", "效果优先。"),
                ],
            },
            "llm": {
                "protocol": "openai",
                "note": "官方三档：效果优先 qwen4-max、均衡 qwen3.7-plus、成本优先 qwen3.8-flash。",
                "models": [
                    _model("qwen3.8-flash", "entry", "成本优先档。"),
                    _model("qwen3.7-plus", "standard", "均衡档。"),
                    _model("qwen4-max", "flagship", "效果优先档。"),
                ],
            },
        },
        "notes": "使用业务空间专属域名时，把 Base URL 改成 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1。",
    },
    {
        "id": "zhipu",
        "label": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "api_key_env": "ZAI_API_KEY",
        "docs_url": "https://docs.bigmodel.cn/cn/guide/start/model-overview",
        "region": "中国",
        "roles": {
            "asr": {
                "protocol": "openai",
                "note": "GLM-ASR 的 OpenAI 兼容端点尚未核实，失败时请改用自定义模式。",
                "models": [
                    _model("GLM-ASR-2512", "entry", "智谱语音转写模型。", verified=False),
                ],
            },
            "ocr": {
                "protocol": "openai",
                "note": "GLM-OCR 文档解析 API 不走对话协议，这里列出的是可读图的对话模型。",
                "models": [
                    _model("GLM-4.7-Flash", "entry", "免费档，日常 OCR 足够。"),
                    _model("GLM-5.2", "standard", "通用对话模型。"),
                    _model("GLM-5.4", "flagship", "最新旗舰，1M 上下文。"),
                ],
            },
            "vision": {
                "protocol": "openai",
                "note": "GLM-4.6V-Flash 为免费视觉模型。",
                "models": [
                    _model("GLM-4.6V-Flash", "entry", "免费视觉模型。"),
                    _model("GLM-5.3-Flash", "standard", "Flash 视觉系列。"),
                    _model("GLM-4.1V-Thinking-Flash", "flagship", "带思考的视觉模型，免费。"),
                ],
            },
            "llm": {
                "protocol": "openai",
                "note": "GLM-4.5/4.5-X 即将下线，建议改用 GLM-4.7 或 GLM-5.4。",
                "models": [
                    _model("GLM-4.7-Flash", "entry", "免费档。"),
                    _model("GLM-5.2", "standard", "通用对话模型。"),
                    _model("GLM-5.4", "flagship", "最新旗舰，1M 上下文。"),
                ],
            },
        },
        "notes": "Base URL 不带 /v1（为 /api/paas/v4）。flash 系列无法通过 /models 发现，需直接填模型 ID。",
    },
    {
        "id": "volcengine",
        "label": "火山方舟（豆包）",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "api_key_env": "ARK_API_KEY",
        "docs_url": "https://docs.volcengine.com/docs/ark/model-list",
        "region": "中国",
        "roles": {
            "ocr": {
                "protocol": "openai",
                "note": "image_url 需 file_id 或 url 二选一，像素须落在 [196, 36000000]。",
                "models": [
                    _model("doubao-seed-2-0-mini-260428", "entry", "最低档（LTS，长期可用）。"),
                    _model("doubao-seed-2-2-turbo-261215", "standard", "速度与效果均衡。"),
                    _model("doubao-seed-2-1-pro-260915", "flagship", "旗舰模型。"),
                ],
            },
            "vision": {
                "protocol": "openai",
                "note": "带「深度思考」标签的模型默认开启思考，需要关闭时用 thinking.type=disabled。",
                "models": [
                    _model("doubao-seed-2-0-mini-260428", "entry", "最低档（LTS）。"),
                    _model("doubao-seed-2-2-turbo-261215", "standard", "均衡档。"),
                    _model("doubao-seed-2-1-pro-260915", "flagship", "旗舰档。"),
                ],
            },
            "llm": {
                "protocol": "openai",
                "note": "Base URL 不带 /v1（为 /api/v3）。",
                "models": [
                    _model("doubao-seed-2-0-mini-260428", "entry", "最低档（LTS）。"),
                    _model("doubao-seed-2-2-turbo-261215", "standard", "均衡档。"),
                    _model("doubao-seed-2-1-pro-260915", "flagship", "旗舰档。"),
                ],
            },
        },
        "notes": "方舟没有 OpenAI 兼容的 ASR/OCR 端点；旧 doubao-seed-1.6 系列已下线。",
    },
    {
        "id": "corp_glm",
        "label": "公司内网 GLM 网关",
        "base_url": "http://10.10.1.226:1120/v1",
        "api_key_env": "CORP_GLM_API_KEY",
        "docs_url": "",
        "region": "中国·内网",
        "roles": {
            "llm": {
                "protocol": "openai",
                "note": "内网 LiteLLM 网关，OpenAI 兼容；只提供对话模型，没有多模态与 ASR 模型，因此只用于纪要生成。",
                "models": [
                    _model("glm-5.3-flash", "entry", "Flash 档，响应最快，纪要生成够用。"),
                    _model("glm-5.2", "standard", "通用对话模型。"),
                    _model("glm-5.1", "standard", "上一代通用对话模型。"),
                    _model("glm-5.3", "flagship", "最新一代通用模型。"),
                    _model("claude-sonnet-4-5", "flagship", "网关代理的 Claude，长文本总结更强。"),
                ],
            },
        },
        "notes": "实测（2026-12）：glm-5.3-flash / glm-5.3 / glm-5.2 / glm-5.1 / claude-sonnet-4-5 支持纯文本对话；"
        "网关没有多模态模型（image_url 返回 400），也没有 ASR 模型（/audio/transcriptions 提示模型名无效）；"
        "claude-sonnet-4-3、qwen4-35b、startlux-4b 实测请求超时。",
    },
    {
        "id": "hunyuan",
        "label": "腾讯混元",
        "base_url": "https://api.hunyuan.cloud.tencent.com/v1",
        "api_key_env": "HUNYUAN_API_KEY",
        "docs_url": "https://cloud.tencent.com/document/product/1823/130051",
        "region": "中国",
        "roles": {
            "asr": {
                "protocol": "openai",
                "note": "混元 ASR 端点不是标准 OpenAI 转写接口，兼容性尚未核实。",
                "models": [
                    _model("hy-asr-3.0", "entry", "混元语音转写模型。", verified=False),
                ],
            },
            "ocr": {
                "protocol": "openai",
                "note": "hy4-flash 为最低档模型。",
                "models": [
                    _model("hy4-flash", "entry", "最低档，1M 上下文。"),
                    _model("hy3", "standard", "标准档。"),
                    _model("hy4", "flagship", "旗舰档。"),
                ],
            },
            "vision": {
                "protocol": "openai",
                "note": "视觉模型输入图片走 OpenAI 兼容格式。",
                "models": [
                    _model("hy4-flash", "entry", "最低档。"),
                    _model("hy-vision-2.0-instruct", "standard", "视觉专用模型。"),
                    _model("hy4", "flagship", "旗舰档。"),
                ],
            },
            "llm": {
                "protocol": "openai",
                "note": "翻译模型使用 hy-mt2-pro 等独立 model id。",
                "models": [
                    _model("hy4-flash", "entry", "最低档。"),
                    _model("hy3", "standard", "标准档。"),
                    _model("hy4", "flagship", "旗舰档。"),
                ],
            },
        },
        "notes": "混元 ASR（hy-asr-3.0 等）走自有端点，本项目适配器暂未覆盖。",
    },
    {
        "id": "siliconflow",
        "label": "硅基流动 SiliconFlow",
        "base_url": "https://api.siliconflow.cn/v1",
        "api_key_env": "SILICONFLOW_API_KEY",
        "docs_url": "https://docs.siliconflow.cn/",
        "region": "中国",
        "roles": {
            "asr": {
                "protocol": "openai",
                "note": "SenseVoiceSmall 明确支持 OpenAI 的 /v1/audio/transcriptions。",
                "models": [
                    _model("FunAudioLLM/SenseVoiceSmall", "entry", "OpenAI 兼容转写端点。"),
                ],
            },
            "ocr": {
                "protocol": "openai",
                "note": "聊天模型 ID 未逐条核实，仅供手工选择。",
                "models": [
                    _model("Qwen/Qwen2.5-7B-Instruct", "entry", "开源小模型。", verified=False),
                    _model("Qwen/Qwen2.5-72B-Instruct", "flagship", "开源大模型。", verified=False),
                ],
            },
            "vision": {
                "protocol": "openai",
                "note": "视觉模型 ID 未逐条核实。",
                "models": [
                    _model("Qwen/Qwen2.5-7B-Instruct", "entry", "开源小模型。", verified=False),
                    _model("Qwen/Qwen2.5-72B-Instruct", "flagship", "开源大模型。", verified=False),
                ],
            },
            "llm": {
                "protocol": "openai",
                "note": "聊天模型 ID 未逐条核实。",
                "models": [
                    _model("Qwen/Qwen2.5-7B-Instruct", "entry", "开源小模型。", verified=False),
                    _model("Qwen/Qwen3-8B", "standard", "新一代开源模型。", verified=False),
                    _model("deepseek-ai/DeepSeek-V3", "flagship", "开源大模型。", verified=False),
                ],
            },
        },
        "notes": "适合本地/私有部署的替代方案；模型 ID 请以控制台实际可用列表为准。",
    },
]


KEY_SURFACES: dict[str, list[dict[str, Any]]] = {
    "minimax_cn": [
        {
            "label": "订阅 Key（M Plan / Coding Plan）",
            "key_prefix": "sk-cp-",
            "base_url": "https://api.minimax.cn/v1",
            "console_url": "https://platform.minimax.cn/console/plan",
            "model_ids": ["MiniMax-M4"],
            "note": "订阅制密钥，只能调用 M 系列模型；另有 Anthropic 兼容面 /anthropic（本项目暂未接入）。",
        },
        {
            "label": "按量付费 Key（平台 API）",
            "key_prefix": "sk-api-",
            "base_url": "https://api.minimax.cn/v1",
            "console_url": "https://platform.minimax.io/console/api-key",
            "model_ids": ["MiniMax-M3.1-Flash", "MiniMax-M4-Highspeed", "asr-1.0"],
            "note": "按调用量计费；ASR 转写（asr-1.0）必须使用这类密钥。",
        },
    ],
}


def provider_ids() -> list[str]:
    return [provider["id"] for provider in PROVIDERS]


def find_provider(provider_id: str) -> dict[str, Any] | None:
    for provider in PROVIDERS:
        if provider["id"] == provider_id:
            return provider
    return None


def providers_for_role(role: str) -> list[dict[str, Any]]:
    """返回支持该角色的服务商列表（不含自定义伪服务商）。"""
    return [provider for provider in PROVIDERS if role in provider["roles"]]


def role_models(provider_id: str, role: str) -> list[dict[str, Any]]:
    """返回某服务商在某角色下的模型列表；服务商不支持该角色时返回空列表。"""
    provider = find_provider(provider_id)
    if not provider:
        return []
    entry = provider["roles"].get(role)
    if not entry:
        return []
    models = entry.get("models") or []
    return sorted(models, key=lambda item: TIER_ORDER.get(item.get("tier", "standard"), 9))


def lowest_model(provider_id: str, role: str) -> dict[str, Any] | None:
    """返回该服务商该角色下的最低档模型（优先已核实的条目）。"""
    models = role_models(provider_id, role)
    if not models:
        return None
    verified = [model for model in models if model.get("verified", True)]
    pool = verified or models
    return min(pool, key=lambda item: TIER_ORDER.get(item.get("tier", "standard"), 9))


def key_surfaces(provider_id: str) -> list[dict[str, Any]]:
    """返回该服务商的密钥种类说明（没有特殊区分时返回空列表）。

    同一服务商存在多套互不通用的密钥体系时（例如 MiniMax 的订阅 Key 与
    按量付费 Key），配置页需要据此提示用户，否则 401 很难自查。
    """

    return [dict(item) for item in KEY_SURFACES.get(provider_id, ())]


def auth_failure_hint(provider_id: str, *, model: str = "", api_key: str = "") -> str:
    """针对 401/403 鉴权失败给出可执行的排查提示。

    只依据目录里声明的密钥前缀与模型清单判断，不猜测服务商内部状态。
    """

    surfaces = key_surfaces(provider_id)
    if not surfaces:
        return ""
    matched = None
    for surface in surfaces:
        prefix = str(surface.get("key_prefix") or "")
        if prefix and api_key.startswith(prefix):
            matched = surface
            break
    if len(surfaces) == 1:
        surface = surfaces[0]
        return (
            f"服务商拒绝了当前密钥。请到 {surface['console_url']} 确认密钥仍然有效、"
            "额度未耗尽，并确认 Base URL 与该密钥所属账号的站点一致"
            f"（{surface['base_url']}）。"
        )
    parts = [
        f"{surface['label']}（前缀 {surface['key_prefix']}，{surface['console_url']}）"
        for surface in surfaces
    ]
    hint = "该服务商的密钥分属不同计费面，不能混用：" + "；".join(parts) + "。"
    if matched is not None:
        model_ids = [str(item) for item in matched.get("model_ids") or []]
        hint += f"当前填写的是 {matched['key_prefix']} 开头的「{matched['label']}」。{matched['note']}"
        if model and model_ids and model not in model_ids:
            hint += f"当前模型 {model} 不在这类密钥的可用范围（{'、'.join(model_ids)}）内。"
    else:
        hint += "当前密钥前缀不属于上面任何一类，请确认复制完整且未过期。"
    return hint


def catalog_payload() -> dict[str, Any]:
    """返回可直接给前端使用的目录结构。"""
    providers: list[dict[str, Any]] = []
    for provider in PROVIDERS:
        roles: dict[str, Any] = {}
        for role, entry in provider["roles"].items():
            models = role_models(provider["id"], role)
            lowest = lowest_model(provider["id"], role)
            roles[role] = {
                "protocol": entry.get("protocol", "openai"),
                "note": entry.get("note", ""),
                "models": [
                    {
                        "id": model["id"],
                        "tier": model["tier"],
                        "tier_label": TIER_LABELS.get(model["tier"], model["tier"]),
                        "note": model.get("note", ""),
                        "verified": bool(model.get("verified", True)),
                    }
                    for model in models
                ],
                "lowest_model": lowest["id"] if lowest else "",
            }
        providers.append(
            {
                "id": provider["id"],
                "label": provider["label"],
                "base_url": provider["base_url"],
                "api_key_env": provider["api_key_env"],
                "docs_url": provider["docs_url"],
                "region": provider.get("region", ""),
                "notes": provider.get("notes", ""),
                "key_surfaces": key_surfaces(provider["id"]),
                "roles": roles,
            }
        )
    return {
        "roles": [{"id": role, "label": ROLE_LABELS[role]} for role in ROLES],
        "tier_labels": TIER_LABELS,
        "providers": providers,
        "custom_provider_id": CUSTOM_PROVIDER_ID,
    }
