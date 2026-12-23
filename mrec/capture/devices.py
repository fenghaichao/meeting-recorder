"""音频设备探测与友好的错误说明。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .com import ensure_com_initialized


class DeviceError(RuntimeError):
    """音频设备不可用。"""


def load_soundcard():
    """返回 soundcard 模块；不可用时抛出带中文说明的 DeviceError。"""
    ensure_com_initialized()
    try:
        import soundcard as sc
    except Exception as exc:  # pragma: no cover - 依赖平台
        raise DeviceError(
            "无法加载 soundcard 音频库。请确认在 Windows 上安装了 requirements.txt，"
            "并检查系统音频服务是否正常运行。"
        ) from exc
    return sc


def _describe_error(exc: Exception) -> str:
    """把底层异常翻译成用户能看懂的一句话。"""
    text = f"{type(exc).__name__}: {exc}"
    if "0x800401f0" in str(exc):
        text += "（音频设备的 COM 通道已失效，重试或重启 mrec 服务即可恢复）"
    return text


def _with_com_retry(func: Callable[[], Any]) -> Any:
    """执行 COM 相关调用；遇到 COM 公寓失效时重建一次再试。"""
    try:
        return func()
    except Exception as exc:
        if "0x800401f0" not in str(exc):
            raise
        ensure_com_initialized(force=True)
        return func()


def _safe_name(obj: Any) -> str:
    return str(getattr(obj, "name", obj))


def _safe_id(obj: Any) -> str:
    return str(getattr(obj, "id", "") or "")


def list_audio_devices() -> dict[str, Any]:
    """列出扬声器（loopback 源）和麦克风，以及系统默认项。"""
    sc = load_soundcard()
    result: dict[str, Any] = {"speakers": [], "microphones": [], "default_speaker": None, "default_microphone": None}
    try:
        for speaker in _with_com_retry(sc.all_speakers):
            result["speakers"].append(
                {
                    "name": _safe_name(speaker),
                    "id": _safe_id(speaker),
                    "channels": int(getattr(speaker, "channels", 0) or 0),
                }
            )
    except Exception as exc:
        result["speaker_error"] = _describe_error(exc)
    try:
        for mic in _with_com_retry(lambda: sc.all_microphones(include_loopback=False)):
            result["microphones"].append(
                {
                    "name": _safe_name(mic),
                    "id": _safe_id(mic),
                    "channels": int(getattr(mic, "channels", 0) or 0),
                }
            )
    except Exception as exc:
        result["microphone_error"] = _describe_error(exc)
    try:
        default_speaker = _with_com_retry(sc.default_speaker)
        if default_speaker is not None:
            result["default_speaker"] = _safe_name(default_speaker)
    except Exception as exc:
        result["default_speaker_error"] = _describe_error(exc)
    try:
        default_mic = _with_com_retry(sc.default_microphone)
        if default_mic is not None:
            result["default_microphone"] = _safe_name(default_mic)
    except Exception as exc:
        result["default_microphone_error"] = _describe_error(exc)
    return result


def resolve_speaker_name(configured: str = "") -> str:
    sc = load_soundcard()
    if configured.strip():
        return configured.strip()
    try:
        speaker = sc.default_speaker()
    except Exception as exc:
        raise DeviceError("没有找到默认扬声器，无法录制系统声音。请检查声卡驱动与默认播放设备。") from exc
    if speaker is None:
        raise DeviceError("没有找到默认扬声器，无法录制系统声音。请检查声卡驱动与默认播放设备。")
    return _safe_name(speaker)


def resolve_microphone_name(configured: str = "") -> str:
    sc = load_soundcard()
    if configured.strip():
        return configured.strip()
    try:
        mic = sc.default_microphone()
    except Exception as exc:
        raise DeviceError("没有找到默认麦克风。请连接麦克风或在配置中指定设备名称。") from exc
    if mic is None:
        raise DeviceError("没有找到默认麦克风。请连接麦克风或在配置中指定设备名称。")
    return _safe_name(mic)


def open_loopback(speaker_name: str, soundcard_module: Any = None) -> Any:
    """按设备名打开 WASAPI loopback；设备名来自系统枚举或用户配置。"""
    sc = soundcard_module or load_soundcard()
    try:
        return sc.get_microphone(id=str(speaker_name), include_loopback=True)
    except Exception as exc:
        raise DeviceError(
            f"无法打开系统声回环设备「{speaker_name}」。请确认设备名称与配置页下拉列表一致、"
            "设备正在播放且未被禁用；蓝牙耳机可改用有线耳机或扬声器。"
        ) from exc


def open_microphone(microphone_name: str, soundcard_module: Any = None) -> Any:
    sc = soundcard_module or load_soundcard()
    try:
        return sc.get_microphone(id=str(microphone_name), include_loopback=False)
    except Exception as exc:
        raise DeviceError(
            f"无法打开麦克风「{microphone_name}」。请确认设备名称与配置页下拉列表一致，"
            "并检查设备是否被其他程序独占。"
        ) from exc
