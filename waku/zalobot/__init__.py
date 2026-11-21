from __future__ import annotations

try:
    from .runtime import get_zalo_runtime_status, start_zalo_bot, stop_zalo_bot
except ImportError as exc:
    _import_err = str(exc)

    async def start_zalo_bot() -> None:
        from waku.logger import logger

        logger.warning(f"Zalo bot disabled: missing dependencies ({_import_err})")

    async def stop_zalo_bot() -> None:
        pass

    def get_zalo_runtime_status() -> dict:
        return {"status": "disabled", "error": f"dependencies missing: {_import_err}"}

__all__ = ["get_zalo_runtime_status", "start_zalo_bot", "stop_zalo_bot"]
