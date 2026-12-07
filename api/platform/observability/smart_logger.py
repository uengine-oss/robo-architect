import logging
import shutil
import sys
import time
import json
import os
import threading
from datetime import datetime
from typing import Optional, Any

class SmartLogger:
    SMART_LOGGER_BLACKLIST_MESSAGES = [
    ]
    LEVEL_PRIORITY = {
        "DEBUG": 0,
        "INFO": 1,
        "WARNING": 2,
        "ERROR": 3,
        "CRITICAL": 4
    }
    _instance = None


    @classmethod
    def instance(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance
    
    # 지나가는 로그를 받아 가는 사람들. 기록만 하고 **아무것도 바꾸지 않는다**.
    #
    # 왜 여기인가 — 무엇이 빠졌는지 세려면 단계마다 수집 코드를 심어야 하는데,
    # 빠지는 자리는 이미 전부 이 함수를 지난다. 한 곳에 붙이면 단계가 늘어도
    # 따라다닐 필요가 없다(ingestion/workflow/skip_ledger.py).
    #
    # `_should_log` **앞**에서 부른다. 기본 최소 수준이 ERROR 라 WARNING 은 파일에
    # 안 남는데, 세야 하는 것 중에 WARNING 이 있다.
    _observers = []

    @classmethod
    def add_observer(cls, fn):
        """같은 함수를 두 번 넣지 않는다 — 모듈이 다시 임포트돼도 한 번만 센다."""
        if fn not in cls._observers:
            cls._observers.append(fn)

    @classmethod
    def remove_observer(cls, fn):
        if fn in cls._observers:
            cls._observers.remove(fn)

    @classmethod
    def log(cls, level, message, category=None, params=None, max_inline_chars=100):
        for _fn in cls._observers:
            try:
                _fn(level, message, category, params)
            except Exception:  # noqa: BLE001 — 기록이 본업(로깅)을 막지 않는다
                logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)
        cls.instance()._log(level, message, category, params, max_inline_chars)


    def __init__(self, 
                 main_log_path=None, 
                 detail_log_dir=None,
                 min_level=None,
                 include_all_min_level=None,
                 console_output=None,
                 file_output=None,
                 remove_log_on_create=None,
                 blacklist_messages=None): 
        self.main_log_path = self._get_env_variable(
            main_log_path, "MAIN_LOG_PATH", "logs/app_flow.jsonl"
        )
        self.detail_log_dir = self._get_env_variable(
            detail_log_dir, "DETAIL_LOG_DIR", "logs/details"
        )
        self.min_level = self._get_env_variable(
            min_level, "MIN_LEVEL", "ERROR"
        )
        self.include_all_min_level = self._get_env_variable(
            include_all_min_level, "INCLUDE_ALL_MIN_LEVEL", "ERROR"
        )
        self.console_output = self._get_env_variable(
            str(console_output) if console_output is not None else None, "CONSOLE_OUTPUT", "True"
        ) == "True"
        self.file_output = self._get_env_variable(
            str(file_output) if file_output is not None else None, "FILE_OUTPUT", "False"
        ) == "True"
        self.remove_log_on_create = self._get_env_variable(
            str(remove_log_on_create) if remove_log_on_create is not None else None, "REMOVE_LOG_ON_CREATE", "False"
        ) == "True"

        self._lock = threading.Lock()
        self._last_timestamp = None
        self._timestamp_counter = 0
        self.blacklist_messages = self._load_blacklist_messages(blacklist_messages)

        if self.file_output:
            dir_paths = [
                os.path.dirname(self.main_log_path), self.detail_log_dir
            ]
            for dir_path in dir_paths:
                if self.remove_log_on_create and os.path.exists(dir_path):
                    shutil.rmtree(dir_path)
            for dir_path in dir_paths:
                os.makedirs(dir_path, exist_ok=True)
    
    def _get_env_variable(self, direct_value: Optional[str], env_key: str, default: str) -> str:
        if direct_value is not None:
            return direct_value
        return os.environ.get(f"SMART_LOGGER_{env_key}", default)

    def _load_blacklist_messages(self, direct_value: Optional[Any] = None):
        """
        로그 message 문자열에 특정 substring 이 포함되면 로깅을 건너뛰기 위한 블랙리스트 목록 로드.

        - direct_value 가 주어지면 그 값을 우선 사용합니다. (list/tuple/set/iterable 또는 str(JSON))
        - 환경변수로도 전달 가능합니다:
          - SMART_LOGGER_BLACKLIST_MESSAGES='["a", "b"]'

        NOTE: 배열의 문자열 중 하나라도 message 에 포함되어 있으면 해당 로그는 기록되지 않습니다.
        """
        raw = direct_value
        if raw is None:
            raw = os.environ.get("SMART_LOGGER_BLACKLIST_MESSAGES")
            if raw is None:
                return self.SMART_LOGGER_BLACKLIST_MESSAGES

        # raw 가 이미 iterable(문자열 제외)인 경우
        if raw is None:
            return []
        if isinstance(raw, str):
            raw_str = raw.strip()
            if not raw_str:
                return []
            # 우선 JSON 배열 파싱 시도: '["a","b"]'
            try:
                parsed = json.loads(raw_str)
                if isinstance(parsed, list):
                    items = parsed
                else:
                    items = []
            except Exception:
                # 혹시 모를 fallback: "a,b" 같은 값도 지원
                items = [s.strip() for s in raw_str.split(",")]
        else:
            try:
                items = list(raw)  # type: ignore[arg-type]
            except Exception:
                items = []

        # 문자열만 추출 + 공백 제거 + 빈 값 제거
        result = []
        for item in items:
            if item is None:
                continue
            s = str(item).strip()
            if not s:
                continue
            result.append(s)
        return result

    def _is_message_blacklisted(self, message: Any) -> bool:
        """
        message 문자열에 blacklist_messages 의 substring 중 하나라도 포함되면 True.
        """
        if not self.blacklist_messages:
            return False
        msg = "" if message is None else str(message)
        if not msg:
            return False
        for needle in self.blacklist_messages:
            if needle in msg:
                return True
        return False

    def _generate_unique_trace_id(self):
        """
        고유한 trace_id를 생성
        동일한 타임스탬프가 연속으로 사용될 경우를 대비해서 _1, _2, _3 ... 접미사를 추가
        """
        current_timestamp = str(int(time.time()))
        
        if self._last_timestamp == current_timestamp:
            self._timestamp_counter += 1
            trace_id = f"{current_timestamp}_{self._timestamp_counter}"
        else:
            self._last_timestamp = current_timestamp
            self._timestamp_counter = 1
            trace_id = f"{current_timestamp}_1"
        
        return trace_id

    def _save_detail_payload(self, trace_id, payload):
        """
        큰 데이터(파라미터)를 별도 JSON 파일로 저장
        """
        filename = f"{trace_id}.json"
        filepath = os.path.join(self.detail_log_dir, filename)
        
        try:
            if self.file_output:
                with open(filepath, 'w', encoding='utf-8') as f:
                    # Keep raw text whenever possible; fall back to `str()` for non-JSON types.
                    json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
            return filename
        except Exception as e:
            return f"Error saving detail: {str(e)}"

    def _should_log(self, level):
        """
        주어진 로그 레벨이 최소 레벨 이상인지 확인
        """
        level_priority = self.LEVEL_PRIORITY.get(level.upper(), 1)
        min_priority = self.LEVEL_PRIORITY.get(self.min_level.upper(), 0)
        return level_priority >= min_priority

    def _should_include_all(self, level):
        """
        주어진 로그 레벨이 모든 파라미터를 강제로 포함시킬 최소 레벨 이상인지 확인
        """
        level_priority = self.LEVEL_PRIORITY.get(level.upper(), 1)
        min_priority = self.LEVEL_PRIORITY.get(self.include_all_min_level.upper(), 3)
        return level_priority >= min_priority

    def _log(self, level, message, category=None, params=None, max_inline_chars=100):
        """
        Args:
            level (str): INFO, ERROR, DEBUG etc.
            message (str): 로그 메시지
            category (str): 로그 카테고리 (예: "auth", "payment", "network" 등)
            params (dict): 상세 파라미터
            max_inline_chars (int): 메인 로그에 포함할 최대 글자 수. 이보다 길면 분리 저장.
        """
        # message 에 특정 substring 이 포함되면 로깅 자체를 하지 않음
        if self._is_message_blacklisted(message):
            return

        if not self._should_log(level):
            return

        timestamp = datetime.now().isoformat()

        log_entry = {
            "timestamp": timestamp,
            "level": level,
            "message": "" if message is None else str(message)
        }

        if category:
            log_entry["category"] = category

        if params:
            params_str = str(params)
            if len(params_str) <= max_inline_chars or self._should_include_all(level):
                log_entry["params_summary"] = params
            
            else:
                trace_id = self._generate_unique_trace_id()
                detail_filename = self._save_detail_payload(trace_id, params)
                
                if detail_filename.startswith("Error"):
                    log_entry["detail_save_error"] = detail_filename
                else:
                    log_entry["has_detail_file"] = True
                    log_entry["detail_ref"] = detail_filename
                
                if isinstance(params, dict):
                    log_entry["params_summary"] = {"keys": list(params.keys())}
                elif isinstance(params, (list, tuple)):
                    log_entry["params_summary"] = {"type": type(params).__name__, "length": len(params)}
                else:
                    log_entry["params_summary"] = {"type": type(params).__name__}

        target_log_path = self.main_log_path
        if self.file_output:
            with self._lock:
                with open(target_log_path, 'a', encoding='utf-8') as f:
                    # Avoid losing logs due to non-JSON-serializable params.
                    f.write(json.dumps(log_entry, ensure_ascii=False, default=str) + "\n")
        
        if self.console_output:
            category_str = f"[{category}]" if category else ""
            # flush=True: ./dev.sh 처럼 stdout 이 파이프면 블록 버퍼링에 걸려
            # 로그가 터미널에 늦게(또는 프로세스 종료까지 아예) 안 나온다.
            if self._should_include_all(level):
                self._print(f"[{level}]{category_str} {message} {params}")
            else :
                self._print(f"[{level}]{category_str} {message}")

    @staticmethod
    def _print(line: str) -> None:
        """**로그 한 줄이 호출자를 죽이지 못하게 한다.**

        한국어 Windows 에서 파이프에 붙은 python 의 stdout 은 cp949 이고, cp949 에
        없는 글자(`—` U+2014, 이모지 등)를 `print` 하면 UnicodeEncodeError 가
        호출자에게 올라간다. 2026-09-30 에 이것이 문서 업로드 인제스천을 Phase 1
        직후 매번 죽였다 — 죽인 것은 로직이 아니라 성공을 알리는 INFO 한 줄이었다
        ("facade produced Phase 1 bundle — using it").

        설치본은 `PYTHONUTF8=1` 로 띄우므로 정상 경로에서는 여기 안 걸린다. 그래도
        남겨 둔다 — 운영자가 백엔드를 손으로 띄우는 경로가 있고, **관측 수단이
        관측 대상을 망가뜨리는 것은 어떤 경우에도 안 된다**.
        """
        try:
            print(line, flush=True)
        except UnicodeEncodeError:
            enc = (getattr(sys.stdout, "encoding", None) or "ascii")
            try:
                print(line.encode(enc, "backslashreplace").decode(enc, "replace"),
                      flush=True)
            except Exception:
                logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)
        except Exception:
            # 파이프가 닫힌 뒤(Electron 종료 중) 등. 로그를 잃는 편이 낫다.
            logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)
