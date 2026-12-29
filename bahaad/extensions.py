"""選用擴充元件的載入點。

維護者另外附帶的選用套件（不在公開原始碼裡）由 `bahaad/_extension_modules.py` 的 `MODULES`
列出——那個檔案不存在（公開原始碼建置）時就沒有任何擴充元件，核心功能完全不受影響。

每個擴充套件用模組層級的**約定屬性／函式**接進來，核心程式只認這些通用名稱：

- `PUBLIC_MODE_ENDPOINTS`／`LOGIN_EXEMPT_ENDPOINTS`：要加進各個 endpoint 白名單的名稱集合
- `BLUEPRINTS`：`("模組路徑:blueprint變數名", ...)`
- `TEMPLATE_SLOTS`：`{插槽名: (樣板路徑, ...)}`，核心樣板用 `ext_templates("插槽名")` 逐一 include
- `ext_<hook>(...)`：核心在特定時機呼叫的掛勾，見各呼叫點；沒有任何擴充回應就回 `default`
"""

from __future__ import annotations

import logging
from importlib import import_module
from typing import Any

logger = logging.getLogger(__name__)

try:
    from bahaad._extension_modules import MODULES as _MODULE_NAMES
except ImportError:
    _MODULE_NAMES = ()

_loaded: list[Any] | None = None


def modules() -> list[Any]:
    """已成功載入的擴充模組（匯入失敗的安靜略過）。"""
    global _loaded
    if _loaded is None:
        found = []
        for name in _MODULE_NAMES:
            try:
                found.append(import_module(name))
            except ImportError:
                continue
        _loaded = found
    return _loaded


def _union(attr: str) -> set:
    out: set = set()
    for mod in modules():
        out |= set(getattr(mod, attr, ()) or ())
    return out


def public_mode_endpoints() -> set:
    return _union("PUBLIC_MODE_ENDPOINTS")


def login_exempt_endpoints() -> set:
    return _union("LOGIN_EXEMPT_ENDPOINTS")


def blueprints() -> list[Any]:
    out = []
    for mod in modules():
        for path in getattr(mod, "BLUEPRINTS", ()) or ():
            module_name, _, attr = path.partition(":")
            try:
                out.append(getattr(import_module(module_name), attr))
            except ImportError:
                continue
    return out


def template_slot(slot: str) -> list[str]:
    out: list[str] = []
    for mod in modules():
        out.extend((getattr(mod, "TEMPLATE_SLOTS", {}) or {}).get(slot, ()))
    return out


def has_hook(name: str) -> bool:
    return any(hasattr(mod, "ext_" + name) for mod in modules())


def hook(name: str, *args: Any, default: Any = None, **kwargs: Any) -> Any:
    """依序問每個擴充，回第一個非 None 的結果；沒有任何擴充回應就回 `default`。"""
    for mod in modules():
        fn = getattr(mod, "ext_" + name, None)
        if fn is None:
            continue
        result = fn(*args, **kwargs)
        if result is not None:
            return result
    return default


def collect_dicts(name: str, *args: Any, **kwargs: Any) -> dict:
    """把每個擴充回傳的 dict 合併成一個。"""
    merged: dict = {}
    for mod in modules():
        fn = getattr(mod, "ext_" + name, None)
        if fn is not None:
            merged.update(fn(*args, **kwargs) or {})
    return merged


def call_all(name: str, *args: Any, **kwargs: Any) -> None:
    for mod in modules():
        fn = getattr(mod, "ext_" + name, None)
        if fn is not None:
            try:
                fn(*args, **kwargs)
            except Exception:  # noqa: BLE001 - 擴充元件出狀況不該拖垮核心
                logger.exception("擴充元件掛勾 %s 執行失敗", name)
