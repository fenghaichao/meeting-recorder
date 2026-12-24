"""核心领域：配置、会话状态、持久化、事件与时钟。"""

from .clock import PausableSessionClock, SessionClock, epoch_ms_now, format_duration, iso_from_epoch_ms, iso_now
from .config import (
    DEFAULT_CONFIG,
    ConfigError,
    ConfigManager,
    deep_merge,
    expand_env,
    load_raw_config,
    validate_config,
)
from .events import EventBus
from .proxy import NoProxyScan, build_client, describe_proxy_environment, normalize_no_proxy
from .session import SessionError, SessionNotFound, SessionStore

__all__ = [
    "ConfigError",
    "ConfigManager",
    "DEFAULT_CONFIG",
    "EventBus",
    "NoProxyScan",
    "PausableSessionClock",
    "SessionClock",
    "SessionError",
    "SessionNotFound",
    "SessionStore",
    "build_client",
    "deep_merge",
    "describe_proxy_environment",
    "epoch_ms_now",
    "expand_env",
    "format_duration",
    "iso_from_epoch_ms",
    "iso_now",
    "load_raw_config",
    "normalize_no_proxy",
    "validate_config",
]
