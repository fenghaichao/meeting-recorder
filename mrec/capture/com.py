"""COM 公寓初始化辅助（Windows 音频设备枚举的前提）。

Windows 的 WASAPI 设备枚举建立在 COM 之上。soundcard 在**首次导入它的线程**上
调用 ``CoInitializeEx(COINIT_MULTITHREADED)``，而 COM 公寓绑定在线程上：一旦那个
线程退出（例如 FastAPI 线程池回收工作线程），进程就失去了唯一的 MTA 公寓，之后
其它线程调用 ``CoCreateInstance`` 会以 ``CO_E_NOTINITIALIZED`` (0x800401f0) 失败，
表现为「设备列表突然读不到、重启服务就好」。

对策：

* 每个要接触 soundcard 的线程都自己初始化一次 MTA（进程内 MTA 是共享的）；
* 主线程再初始化一次，让公寓在整个进程生命周期内保持存活。

线程退出时 COM 运行时会自行清理，不需要手动 ``CoUninitialize``。
"""

from __future__ import annotations

import sys
import threading

_COINIT_MULTITHREADED = 0x0
_S_OK = 0
_S_FALSE = 1

_state = threading.local()


def _preload_soundcard() -> None:
    """在初始化 COM 之前确保 soundcard 已被导入。

    soundcard 的 ``check_error`` 只接受 ``S_OK``：如果本线程先调用
    ``CoInitializeEx`` 再导入 soundcard，它内部的第二次初始化会返回
    ``S_FALSE`` 并让导入直接失败。因此导入必须先于 COM 初始化。
    """
    if "soundcard" in sys.modules:
        return
    try:
        import soundcard  # noqa: F401
    except Exception:  # pragma: no cover - 依赖平台；真正的错误在 load_soundcard 报
        pass


def ensure_com_initialized(*, force: bool = False) -> bool:
    """确保当前线程可以安全使用 COM。

    返回 True 表示本线程此前没有 COM 状态、由本函数负责初始化。线程退出时 COM
    运行时会自动释放，因此调用方无需反初始化。

    ``force=True`` 时会无视线程内缓存再次调用 ``CoInitializeEx``，用于设备枚举
    失败后的自愈重试（例如线程的 COM 已被意外反初始化）。
    """
    if sys.platform != "win32":
        return False
    if not force and getattr(_state, "ready", False):
        return bool(getattr(_state, "owned", False))
    _preload_soundcard()
    owned = False
    try:
        import ctypes

        ole32 = ctypes.WinDLL("ole32")
        hr = ole32.CoInitializeEx(ctypes.c_void_p(None), ctypes.c_uint(_COINIT_MULTITHREADED))
        code = hr & 0xFFFFFFFF
        # S_OK / S_FALSE：线程现在具备 MTA 公寓。
        # RPC_E_CHANGED_MODE(0x80010106)：线程早已是 STA，同样可用，只是不能反初始化。
        owned = code in (_S_OK, _S_FALSE)
    except Exception:  # pragma: no cover - 依赖平台
        owned = False
    _state.ready = True
    _state.owned = owned
    return owned
