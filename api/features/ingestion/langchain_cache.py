"""
LangChain cache toggling (feature-local).

This mirrors robo-architect's ability to speed up repeated extractions by enabling a SQLite cache.

Default behavior: cache is **on** by default during ingestion (env-flag overridable
via `INGESTION_CACHE_DEFAULT=0`). Call `ensure_default_cache_state()` once at
process startup (e.g. from FastAPI lifespan) so the default takes effect.
"""

from __future__ import annotations

from pathlib import Path
from api.platform.env import env_flag
from api.platform.observability.smart_logger import SmartLogger

_cache_enabled = False
_default_applied = False


def _safe_sqlite_cache(path: str):
    """캐시 읽기·쓰기 실패가 **생성을 멈추지 않게** 감싼 SQLiteCache.

    같은 프롬프트가 동시에 두 번 돌면(같은 문서를 두 사람이 동시에 생성 · 한 실행 안의 같은 조각)
    둘 다 캐시에 없다고 보고 LLM 을 부른 뒤 **같은 키를 두 번 INSERT** 한다 → UNIQUE 위반
    (IntegrityError)이 `llm.invoke` 밖으로 터져 워크플로 전체가 오류로 끝났다(2026-12-03 동시 실행
    시험에서 재현). 동시 쓰기의 `database is locked` 도 같다. 캐시는 빠르게 하려는 것이지 결과가
    아니므로, 실패는 경고만 남기고 지나간다(읽기 실패 = 캐시에 없음).
    """
    from langchain_community.cache import SQLiteCache

    class SafeSQLiteCache(SQLiteCache):
        def lookup(self, prompt, llm_string):
            try:
                return super().lookup(prompt, llm_string)
            except Exception as exc:  # noqa: BLE001
                SmartLogger.log("WARNING", "LLM 캐시 읽기 실패 — 캐시 없이 진행",
                                category="ingestion.cache.lookup_failed",
                                params={"error_type": type(exc).__name__})
                return None

        def update(self, prompt, llm_string, return_val):
            try:
                super().update(prompt, llm_string, return_val)
            except Exception as exc:  # noqa: BLE001
                SmartLogger.log("WARNING", "LLM 캐시 쓰기 실패 — 결과는 그대로 쓴다(동시 같은 프롬프트 등)",
                                category="ingestion.cache.update_failed",
                                params={"error_type": type(exc).__name__})

    return SafeSQLiteCache(database_path=path)


def enable_langchain_cache() -> bool:
    """Enable LangChain SQLite cache for faster repeated LLM calls."""
    global _cache_enabled
    if _cache_enabled:
        return True

    try:
        from langchain_community.cache import SQLiteCache  # noqa: F401 — 있는지만 본다
        from langchain_core.globals import set_llm_cache
    except Exception:
        # Optional dependency; fail gracefully
        SmartLogger.log("ERROR", "Failed to enable LangChain cache", category="ingestion")
        return False

    try:
        cache_dir = Path(__file__).resolve().parent / ".cache"
        cache_dir.mkdir(exist_ok=True)
        cache_file = cache_dir / "langchain_cache.db"
        set_llm_cache(_safe_sqlite_cache(str(cache_file)))
        _cache_enabled = True
        return True
    except Exception:
        return False


def disable_langchain_cache() -> bool:
    """Disable LangChain cache."""
    global _cache_enabled
    try:
        from langchain_core.globals import set_llm_cache
    except Exception:
        _cache_enabled = False
        return True

    try:
        set_llm_cache(None)
        _cache_enabled = False
        return True
    except Exception:
        return False


def is_cache_enabled() -> bool:
    return _cache_enabled


def ensure_default_cache_state() -> bool:
    """Apply the env-driven default exactly once at process startup.

    Default: ON (cache enabled). Override with `INGESTION_CACHE_DEFAULT=0` in
    environment to start with cache off.

    Idempotent: subsequent calls are no-ops. Manual `enable_langchain_cache()` /
    `disable_langchain_cache()` calls (e.g. via the /api/ingest/cache/* router
    endpoints) take precedence after startup.
    """
    global _default_applied
    if _default_applied:
        return _cache_enabled
    _default_applied = True
    default_on = env_flag("INGESTION_CACHE_DEFAULT", True)
    if default_on:
        ok = enable_langchain_cache()
        SmartLogger.log(
            "INFO",
            f"Ingestion cache default state applied: enabled={ok}",
            category="ingestion.cache.default",
            params={"default": True, "enabled": _cache_enabled},
        )
        return ok
    SmartLogger.log(
        "INFO",
        "Ingestion cache default state applied: disabled (INGESTION_CACHE_DEFAULT=0)",
        category="ingestion.cache.default",
        params={"default": False, "enabled": False},
    )
    return False


