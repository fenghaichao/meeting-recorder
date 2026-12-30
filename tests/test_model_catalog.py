"""模型目录测试：服务商、角色、档位与自动选中最低档模型的行为。

目录是纯数据 + 纯函数，不访问网络，也不依赖任何真实 API Key。
"""

from __future__ import annotations

from mrec.core.model_catalog import (
    CUSTOM_PROVIDER_ID,
    PROVIDERS,
    ROLES,
    TIER_LABELS,
    TIER_ORDER,
    auth_failure_hint,
    catalog_payload,
    find_provider,
    key_surfaces,
    lowest_model,
    provider_ids,
    providers_for_role,
    role_models,
)


def test_catalog_covers_all_roles() -> None:
    assert set(ROLES) == {"asr", "ocr", "vision", "llm"}
    for role in ROLES:
        assert providers_for_role(role), f"{role} 至少要有一个可用服务商"


def test_provider_ids_are_unique_and_lookup_works() -> None:
    ids = provider_ids()
    assert len(ids) == len(set(ids))
    assert find_provider("deepseek") is not None
    assert find_provider("not-a-provider") is None
    assert CUSTOM_PROVIDER_ID not in ids


def test_models_are_sorted_by_tier() -> None:
    models = role_models("minimax_cn", "llm")
    tiers = [model["tier"] for model in models]
    assert tiers == sorted(tiers, key=lambda tier: TIER_ORDER[tier])
    assert models[0]["id"] == "MiniMax-M3.1-Flash"


def test_lowest_model_is_the_entry_tier() -> None:
    for provider in PROVIDERS:
        for role in provider["roles"]:
            lowest = lowest_model(provider["id"], role)
            assert lowest is not None
            assert lowest["tier"] == "entry", f"{provider['id']}/{role} 的最低档应为 entry"
            verified = [model for model in role_models(provider["id"], role) if model["verified"]]
            if verified:
                assert lowest["verified"] is True, f"{provider['id']}/{role} 应优先选已核实的条目"


def test_lowest_model_prefers_verified_entries() -> None:
    """有已核实条目时优先选已核实的最低档；全未核实时仍给出最低档但标记出来。"""
    lowest = lowest_model("zhipu", "llm")
    assert lowest["id"] == "GLM-4.7-Flash"
    assert lowest["verified"] is True
    fallback = lowest_model("siliconflow", "llm")
    assert fallback["tier"] == "entry"
    assert fallback["verified"] is False


def test_payload_shape_is_frontend_ready() -> None:
    payload = catalog_payload()
    assert [role["id"] for role in payload["roles"]] == list(ROLES)
    assert payload["tier_labels"] == TIER_LABELS
    assert payload["custom_provider_id"] == CUSTOM_PROVIDER_ID
    assert payload["providers"]
    for provider in payload["providers"]:
        assert provider["id"] and provider["label"]
        assert provider["base_url"].startswith(("https://", "http://"))
        if provider["base_url"].startswith("http://"):
            # 明文 HTTP 只允许内网地址，公共服务商必须走 TLS。
            assert provider["id"] == "corp_glm", f"{provider['id']} 不应使用明文 HTTP"
        assert provider["api_key_env"]
        for role, entry in provider["roles"].items():
            assert entry["protocol"]
            assert entry["models"], f"{provider['id']}/{role} 缺少模型列表"
            assert entry["lowest_model"] == lowest_model(provider["id"], role)["id"]
            for model in entry["models"]:
                assert model["id"]
                assert model["tier"] in TIER_LABELS
                assert model["tier_label"] == TIER_LABELS[model["tier"]]


def test_minimax_asr_uses_native_protocol() -> None:
    payload = catalog_payload()
    minimax = next(item for item in payload["providers"] if item["id"] == "minimax_cn")
    assert minimax["roles"]["asr"]["protocol"] == "minimax_asr"
    assert minimax["roles"]["llm"]["protocol"] == "openai"


def test_minimax_declares_two_key_surfaces() -> None:
    surfaces = key_surfaces("minimax_cn")
    assert len(surfaces) == 2
    prefixes = {surface["key_prefix"] for surface in surfaces}
    assert prefixes == {"sk-cp-", "sk-api-"}
    for surface in surfaces:
        assert surface["console_url"].startswith("https://")
        assert surface["model_ids"]
    assert key_surfaces("deepseek") == []


def test_auth_failure_hint_points_at_the_right_key_type() -> None:
    hint = auth_failure_hint(
        "minimax_cn",
        model="MiniMax-M3.1-Flash",
        api_key="sk-cp-abc",
    )
    assert "sk-cp-" in hint and "sk-api-" in hint
    assert "MiniMax-M3.1-Flash" in hint
    assert "platform.minimax.cn/console/plan" in hint
    assert "platform.minimax.io/console/api-key" in hint


def test_auth_failure_hint_is_empty_without_key_surface_knowledge() -> None:
    assert auth_failure_hint("deepseek", model="deepseek-chat", api_key="sk-x") == ""
    assert auth_failure_hint("", model="", api_key="") == ""


def test_payload_exposes_key_surfaces() -> None:
    payload = catalog_payload()
    minimax = next(item for item in payload["providers"] if item["id"] == "minimax_cn")
    assert minimax["key_surfaces"]
    deepseek = next(item for item in payload["providers"] if item["id"] == "deepseek")
    assert deepseek["key_surfaces"] == []


def test_corp_gateway_only_offers_the_llm_role() -> None:
    """内网网关没有多模态与 ASR 模型，只能承接纪要生成。"""
    llm_providers = {provider["id"] for provider in providers_for_role("llm")}
    assert "corp_glm" in llm_providers
    for role in ("asr", "ocr", "vision"):
        assert "corp_glm" not in {provider["id"] for provider in providers_for_role(role)}


def test_corp_gateway_defaults_to_the_flash_model() -> None:
    provider = find_provider("corp_glm")
    assert provider is not None
    assert provider["base_url"] == "http://10.10.1.226:1120/v1"
    assert provider["roles"]["llm"]["protocol"] == "openai"
    assert lowest_model("corp_glm", "llm")["id"] == "glm-5.3-flash"
    models = {model["id"] for model in role_models("corp_glm", "llm")}
    assert {"glm-5.3-flash", "glm-5.3", "glm-5.2", "glm-5.1", "claude-sonnet-4-5"} <= models
