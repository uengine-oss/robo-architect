"""
플랫폼 공통 스킬 러너. 038 skill_runner.py에서 승격.
PTY 기반 claude CLI 호출 + 스트리밍 라인 generator.
"""

from __future__ import annotations
import logging

import asyncio
import json
import os
import queue
import re
import shutil
import subprocess  # nosec B404 # 인자 목록 실행만 쓴다(shell=True 없음)
import threading
from pathlib import Path
from typing import AsyncGenerator

from api.platform.observability.smart_logger import SmartLogger
from api.platform.skill_execution_strategy import (
    OpenAICompatibleSkillStrategy,
    skill_runner_provider,
)

_PROJECT_ROOT = Path(__file__).parents[2]

# claude CLI 스킬 호출은 로컬에 로그인된 Claude Code 세션(구독)을 써야 한다.
# 그런데 .env(LLM provider용)에 들어있는 ANTHROPIC_API_KEY가 load_dotenv()로
# 프로세스 환경에 올라가면, 상속받은 claude 서브프로세스가 로컬 로그인 대신
# 그 키로 API 인증을 시도해 무효 키일 때 "Invalid API key"로 깨진다.
# → 스킬 서브프로세스 환경에서 Anthropic 인증 변수를 제거해 항상 로컬 세션을 쓰게 한다.
def _skill_env() -> dict:
    env = dict(os.environ)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(k, None)
    # spec 052 실측: MCP 결과가 CLI 기본 토큰 한도를 넘으면 스킬이 내용 대신 에러 문장만
    # 받는다(레거시 근거 조용한 미수신). 1차 방어는 analyzer 의 summary 축약이고,
    # 이 상향은 여유분(대형 코퍼스)의 보조 방어다.
    env.setdefault("MAX_MCP_OUTPUT_TOKENS", "60000")
    return env


# ★Windows hang 근본수정: `claude` 는 npm 글로벌 shim `claude.CMD` 로 잡힌다
# (cmd.exe 경유 → claude.exe %*). 이 cmd.exe 중간 계층이 스트리밍 stdout 파이프를
# 자식에게 안 이어줘서 subprocess 가 출력을 영영 못 받고 hang 한다(--version 등
# 즉시종료는 되고 -p 스트리밍만 막힘 — 실측 확정). 실제 claude.exe 를 직접 스폰해 우회.
def _resolve_claude_bin() -> str:
    found = shutil.which("claude")
    if found and found.lower().endswith((".cmd", ".bat", ".ps1")):
        exe = (Path(found).parent / "node_modules" / "@anthropic-ai"
               / "claude-code" / "bin" / "claude.exe")
        if exe.exists():
            return str(exe)
    return found or "claude"


# robo-cluster(spec 044): 레거시 코드 의미검색 MCP. 스킬 cwd(저장소 루트)에는 .mcp.json 이
# 없어 프로젝트 스코프 발견이 안 되므로 --mcp-config 로 명시 주입한다.
# analyzer 가 내려가 있으면 도구만 안 보일 뿐 스킬 실행은 정상 진행된다.
def cluster_mcp_url() -> str:
    return os.getenv("ROBO_CLUSTER_MCP_URL", "http://127.0.0.1:5502/robo/mcp/")


def _mcp_args() -> list[str]:
    config = {"mcpServers": {"robo-cluster": {"type": "http", "url": cluster_mcp_url()}}}
    return ["--mcp-config", json.dumps(config)]

# 영어 모드(데스크톱 ROBO_LANG=en): 스킬 본문과 사람 프롬프트는 한국어로 쓰여 있어 결과도 한국어로
# 나온다. 앱 언어가 영어면 생성 결과를 영어로 쓰라는 지시를 사람 프롬프트 끝에 덧붙인다.
# 요청 언어(contextvar)는 백그라운드 실행에서 비어 en-US 로 떨어지므로 쓰지 않는다 — 한국어 모드는 그대로.
_ENGLISH_OUTPUT_DIRECTIVE = (
    "\n\n---\nOUTPUT LANGUAGE: English. Write every human-readable value you produce in English — "
    "names and descriptions of bounded contexts, features, user stories, acceptance criteria (Given/When/Then), "
    "processes and steps, plan text, decisions, task titles, reasons, summaries, and every narration or progress "
    "line — even where the instructions above say to write in Korean. Keep code identifiers in their usual form "
    "(e.g. PascalCase aggregates, commands, events) and keep protocol markers exactly as specified."
)


def _with_output_language(human_prompt: str) -> str:
    if os.environ.get("ROBO_LANG", "").lower().startswith("en"):
        return human_prompt + _ENGLISH_OUTPUT_DIRECTIVE
    return human_prompt


# _stream_process_chunks 내부 큐 종료/에러 신호용 센티넬.
_STREAM_DONE = object()
_STREAM_ERR = object()


def skill_path(skill_root: str, skill_name: str) -> Path:
    """skills/{skill_root}/{skill_name}/SKILL.md 절대 경로를 반환한다."""
    return _PROJECT_ROOT / "skills" / skill_root / skill_name / "SKILL.md"


def _run_process_sync(
    cmd: list[str], cwd: str, timeout: int, stdin_data: bytes | None = None
) -> subprocess.CompletedProcess:
    """블로킹 subprocess.run. 워커 스레드에서 호출된다."""
    # stdin=DEVNULL: 무인 스폰이므로 stdin 을 명시적으로 닫는다(상속된 터미널 입력 대기 방지).
    return subprocess.run(cmd, capture_output=True, cwd=cwd, timeout=timeout,
                          env=_skill_env(), input=stdin_data)  # nosec B603 # 인자 목록 실행(shell 미사용) · 실행 파일은 절대 경로 · 사용자 값은 인자 하나로만 전달


async def _stream_process_chunks(
    cmd: list[str], cwd: str, timeout: int
) -> AsyncGenerator[bytes, None]:
    """
    cmd 를 블로킹 subprocess 로 실행하고 stdout 바이트 청크를 도착하는 즉시 yield 한다.
    스폰·읽기는 전용 워커 스레드에서 수행하므로 이벤트 루프 종류와 무관하게 동작한다.

    - bufsize=0(언버퍼드): proc.stdout.read(n)가 데이터가 도착하는 즉시 반환 → 실시간 스트리밍 보존.
    - stderr 는 별도 스레드에서 끝까지 비워 파이프 버퍼 풀(deadlock)을 방지한다.
    - 소비자(async generator) 종료 시 finally 에서 서브프로세스를 확실히 kill 한다.
    """
    q: queue.Queue = queue.Queue(maxsize=256)
    holder: dict = {}

    def _reader() -> None:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,  # 무인 스폰: stdin 을 닫아 상속된 터미널 입력 대기(hang) 방지
                cwd=cwd,
                bufsize=0,
                env=_skill_env(),
            )  # nosec B603 # 인자 목록 실행(shell 미사용) · 실행 파일은 절대 경로 · 사용자 값은 인자 하나로만 전달
            holder["proc"] = proc
            # stderr 드레인 스레드: 읽지 않으면 stderr 파이프가 차서 child 가 멈출 수 있다.
            threading.Thread(
                target=lambda: proc.stderr.read() if proc.stderr else None,
                daemon=True,
            ).start()
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                q.put(chunk)
        except Exception as e:  # noqa: BLE001 - 메인 코루틴으로 그대로 전달
            q.put((_STREAM_ERR, e))
        finally:
            q.put(_STREAM_DONE)

    threading.Thread(target=_reader, daemon=True).start()

    try:
        while True:
            item = await asyncio.wait_for(asyncio.to_thread(q.get), timeout=timeout)
            if item is _STREAM_DONE:
                break
            if isinstance(item, tuple) and item and item[0] is _STREAM_ERR:
                raise item[1]
            yield item
    finally:
        proc = holder.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)


async def _stream_process_chunks_with_stdin(
    cmd: list[str], cwd: str, timeout: int, stdin_data: bytes
) -> AsyncGenerator[bytes, None]:
    """Stream stdout while forwarding the complete prompt through stdin.

    Keeping the prompt out of ``cmd`` avoids the Windows CreateProcess command
    line limit.  A dedicated writer prevents a large stdin payload from
    blocking stdout/stderr drainage.
    """
    q: queue.Queue = queue.Queue(maxsize=256)
    holder: dict = {}

    def _reader() -> None:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.PIPE,
                cwd=cwd,
                bufsize=0,
                env=_skill_env(),
            )  # nosec B603 # 인자 목록 실행(shell 미사용) · 실행 파일은 절대 경로 · 사용자 값은 인자 하나로만 전달
            holder["proc"] = proc

            def _write_stdin() -> None:
                try:
                    if proc.stdin is None:
                        raise RuntimeError("stdin 파이프가 없다")
                    proc.stdin.write(stdin_data)
                    proc.stdin.flush()
                finally:
                    if proc.stdin is not None:
                        proc.stdin.close()

            threading.Thread(target=_write_stdin, daemon=True).start()

            # stderr 는 버리지 않고 모은다. 스킬(claude)이 인증 실패·토큰 초과·크래시로
            # 죽으면 원인은 stderr 로만 나오는데, 이걸 버리면 "출력 0줄로 정상 종료"와
            # 구분이 안 돼 상위에서 PARSE_FAILED 로만 보이고 진짜 원인이 사라진다.
            err_chunks: list[bytes] = []

            def _drain_stderr() -> None:
                try:
                    if proc.stderr is not None:
                        err_chunks.append(proc.stderr.read())
                except Exception:  # noqa: BLE001
                    logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)

            err_thread = threading.Thread(target=_drain_stderr, daemon=True)
            err_thread.start()

            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                q.put(chunk)

            rc = proc.wait()
            err_thread.join(timeout=5)
            err_text = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
            if err_text:
                SmartLogger.log("ERROR", f"skill stderr ({cmd[0]}): {err_text[-4000:]}",
                                category="platform.skill_runner.stderr",
                                params={"returncode": rc})
            # -9/-15 는 소비자 쪽 취소(SSE 끊김 → finally 의 proc.kill())라 실패가 아니다.
            if rc not in (0, -9, -15):
                q.put((_STREAM_ERR, RuntimeError(
                    f"스킬 프로세스가 코드 {rc} 로 종료했습니다: "
                    f"{err_text[-2000:] or '(stderr 없음)'}")))
        except Exception as e:  # noqa: BLE001
            q.put((_STREAM_ERR, e))
        finally:
            q.put(_STREAM_DONE)

    threading.Thread(target=_reader, daemon=True).start()

    try:
        while True:
            item = await asyncio.wait_for(asyncio.to_thread(q.get), timeout=timeout)
            if item is _STREAM_DONE:
                break
            if isinstance(item, tuple) and item and item[0] is _STREAM_ERR:
                raise item[1]
            yield item
    finally:
        proc = holder.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)


async def run_skill_once(
    skill_root: str,
    skill_name: str,
    human_prompt: str,
    timeout: int = 120,
    add_dirs: list[str] | None = None,
) -> str | None:
    """
    스킬을 단회 실행하고 stdout 전체를 문자열로 반환한다.
    JSON 블록 추출이 필요한 경우 호출자가 직접 파싱.
    """
    human_prompt = _with_output_language(human_prompt)
    sf = skill_path(skill_root, skill_name)

    if not sf.exists():
        SmartLogger.log("ERROR", f"Skill not found: {sf}",
                        category="platform.skill_runner.not_found", params={"skill": skill_name})
        return None

    if skill_runner_provider() == "openai_compatible":
        strategy = OpenAICompatibleSkillStrategy(
            project_root=_PROJECT_ROOT,
            cwd=_PROJECT_ROOT,
            add_dirs=add_dirs,
        )
        SmartLogger.log("INFO", f"Invoking OpenAI-compatible skill: {skill_name}",
                        category="platform.skill_runner.start",
                        params={"skill": skill_name, "provider": "openai_compatible"})
        try:
            return (await strategy.run(
                sf.read_text(encoding="utf-8"), human_prompt
            )).strip()
        except Exception as e:
            SmartLogger.log("ERROR", f"Skill {skill_name} error: {e}",
                            category="platform.skill_runner.error",
                            params={"skill": skill_name, "error": str(e),
                                    "provider": "openai_compatible"})
            return None

    claude_bin = _resolve_claude_bin()

    cmd = [
        claude_bin, "-p",
        "--system-prompt-file", str(sf),
        "--output-format", "text",
        "--dangerously-skip-permissions",
        *_mcp_args(),
    ]
    for d in (add_dirs or []):
        cmd += ["--add-dir", d]

    SmartLogger.log("INFO", f"Invoking skill: {skill_name}",
                    category="platform.skill_runner.start",
                    params={"skill": skill_name})
    proc: asyncio.subprocess.Process | None = None
    try:
        # 루프-무관 블로킹 subprocess 를 워커 스레드에서 실행 (헤더 주석 참조).
        completed = await asyncio.to_thread(
            _run_process_sync, cmd, str(_PROJECT_ROOT), timeout,
            human_prompt.encode("utf-8"),
        )
        raw = completed.stdout.decode("utf-8", errors="replace").strip()

        stderr_str = completed.stderr.decode("utf-8", errors="replace").strip()
        if stderr_str:
            SmartLogger.log("WARN", f"Skill {skill_name} stderr: {stderr_str[:200]}",
                            category="platform.skill_runner.stderr", params={"skill": skill_name})

        SmartLogger.log("INFO", f"Skill {skill_name} done",
                        category="platform.skill_runner.done", params={"skill": skill_name})
        return raw

    except subprocess.TimeoutExpired:
        SmartLogger.log("ERROR", f"Skill {skill_name} timeout",
                        category="platform.skill_runner.timeout", params={"skill": skill_name})
    except Exception as e:
        SmartLogger.log("ERROR", f"Skill {skill_name} error: {e}",
                        category="platform.skill_runner.error",
                        params={"skill": skill_name, "error": str(e)})
    finally:
        # On timeout/cancel/error the `claude` CLI keeps running unless we kill it.
        # communicate() doesn't reap on TimeoutError → orphan accumulation + slowdown.
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)
    return None


async def run_skill_lines(
    skill_root: str,
    skill_name: str,
    human_prompt: str,
    add_dirs: list[str] | None = None,
    cwd: str | None = None,
) -> AsyncGenerator[str, None]:
    """
    스킬을 실행하고 stdout 라인을 하나씩 yield하는 async generator.
    --output-format stream-json 으로 실시간 tool-use 이벤트를 포함해 스트리밍.
    protocol lines (TASK_START:, TASK_DONE:, PHASE:) + TOOL:ToolName:path 형식으로 yield.
    """
    human_prompt = _with_output_language(human_prompt)
    sf = skill_path(skill_root, skill_name)

    if not sf.exists():
        SmartLogger.log("ERROR", f"Skill not found: {sf}",
                        category="platform.skill_runner.not_found", params={"skill": skill_name})
        yield "PHASE:error"
        return

    if skill_runner_provider() == "openai_compatible":
        strategy = OpenAICompatibleSkillStrategy(
            project_root=_PROJECT_ROOT,
            cwd=Path(cwd).resolve() if cwd else _PROJECT_ROOT,
            add_dirs=add_dirs,
        )
        SmartLogger.log("INFO", f"Streaming OpenAI-compatible skill: {skill_name}",
                        category="platform.skill_runner.stream_start",
                        params={"skill": skill_name, "provider": "openai_compatible"})
        try:
            async for line in strategy.lines(
                sf.read_text(encoding="utf-8"), human_prompt
            ):
                yield line
        except (GeneratorExit, asyncio.CancelledError):
            raise
        except Exception as e:
            SmartLogger.log("ERROR", f"Skill stream error: {skill_name}: {type(e).__name__}: {e}",
                            category="platform.skill_runner.stream_error",
                            params={"skill": skill_name, "error": str(e),
                                    "errorType": type(e).__name__,
                                    "provider": "openai_compatible"})
            yield "PHASE:error"
        return

    claude_bin = _resolve_claude_bin()

    cmd = [
        claude_bin, "-p",
        "--system-prompt-file", str(sf),
        "--output-format", "stream-json",
        "--verbose",
        # 토큰 단위 실시간 스트리밍. 이게 없으면 assistant 메시지가 완성된 뒤
        # 전체 텍스트(narration+JSON)가 한 번에 도착해 "한꺼번에 덤프"되어 보인다.
        "--include-partial-messages",
        "--dangerously-skip-permissions",
        *_mcp_args(),
    ]
    for d in (add_dirs or []):
        cmd += ["--add-dir", d]

    SmartLogger.log("INFO", f"Streaming skill (stream-json): {skill_name}",
                    category="platform.skill_runner.stream_start",
                    params={"skill": skill_name})

    chunks: AsyncGenerator[bytes, None] | None = None
    try:
        # 루프-무관 블로킹 subprocess + 워커 스레드 (헤더 주석 참조).
        # create_subprocess_exec 를 쓰면 Windows --reload(SelectorEventLoop)에서
        # NotImplementedError 로 즉사한다.
        chunks = _stream_process_chunks_with_stdin(
            cmd,
            cwd or str(_PROJECT_ROOT),
            timeout=1800,
            stdin_data=human_prompt.encode("utf-8"),
        )

        text_buffer = ""
        raw_buf = b""
        # 토큰 델타로 텍스트를 이미 스트리밍했는지 추적.
        # True면 뒤따라오는 assistant/result 이벤트의 텍스트는 중복이므로 무시.
        streamed_text = False
        # spec 053: robo-cluster 검색/상세 tool_use id → typed 요청. 결과를 정확히 짝짓는다.
        from api.platform.legacy_tool_events import encode_event, tool_kind
        _legacy_tools: dict[str, dict] = {}

        while True:
            try:
                chunk = await chunks.__anext__()
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError:
                SmartLogger.log("ERROR", f"Skill stream timeout (1800s): {skill_name}",
                                category="platform.skill_runner.stream_timeout",
                                params={"skill": skill_name})
                yield "PHASE:error"
                return

            raw_buf += chunk
            while b"\n" in raw_buf:
                json_bytes, raw_buf = raw_buf.split(b"\n", 1)
                json_line = json_bytes.decode("utf-8", errors="replace").strip()
                if not json_line:
                    continue

                try:
                    event = json.loads(json_line)
                except json.JSONDecodeError:
                    continue

                evt_type = event.get("type", "")

                # 1) 토큰 단위 실시간 스트리밍 (--include-partial-messages)
                if evt_type == "stream_event":
                    se = event.get("event", {})
                    se_type = se.get("type", "")
                    if se_type == "content_block_delta":
                        delta = se.get("delta", {})
                        if delta.get("type") == "text_delta":
                            streamed_text = True
                            text_buffer += delta.get("text", "")
                            while "\n" in text_buffer:
                                proto_line, text_buffer = text_buffer.split("\n", 1)
                                proto_line = proto_line.strip()
                                if proto_line:
                                    yield proto_line
                    elif se_type == "content_block_stop":
                        # 텍스트 블록 종료 시 마지막(개행 없는) 라인 flush
                        if text_buffer.strip():
                            yield text_buffer.strip()
                            text_buffer = ""

                # 2) assistant 이벤트: tool_use는 여기서(완성된 input) 추출.
                #    텍스트는 델타로 이미 스트리밍했으면 중복이므로 skip.
                elif evt_type == "assistant":
                    content = event.get("message", {}).get("content", [])
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "text":
                            if streamed_text:
                                continue  # 델타로 이미 출력됨
                            text_buffer += block.get("text", "")
                            while "\n" in text_buffer:
                                proto_line, text_buffer = text_buffer.split("\n", 1)
                                proto_line = proto_line.strip()
                                if proto_line:
                                    yield proto_line
                        elif block.get("type") == "tool_use":
                            tool_name = block.get("name", "")
                            tool_input = block.get("input", {})
                            file_path = (
                                tool_input.get("file_path")
                                or tool_input.get("path")
                                or ""
                            )
                            yield f"TOOL:{tool_name}:{file_path}"
                            kind = tool_kind(tool_name)
                            tool_use_id = block.get("id", "")
                            if kind and tool_use_id:
                                tracked = {
                                    "kind": kind,
                                    "tool_name": tool_name,
                                    "input": dict(tool_input),
                                }
                                _legacy_tools[tool_use_id] = tracked
                                yield encode_event(
                                    phase="request", kind=kind, tool_use_id=tool_use_id,
                                    tool_name=tool_name, tool_input=tracked["input"],
                                )

                # 2-b) user 이벤트(spec 052): tool_result 는 여기로 온다 — robo-cluster 결과만
                #     마커로 표면화(그 외 도구 결과는 종전대로 무시). 소비자는 proposal_lifecycle
                #     의 legacy_provenance 가 유일하다.
                elif evt_type == "user":
                    content = event.get("message", {}).get("content", [])
                    for block in content:
                        if not isinstance(block, dict) or block.get("type") != "tool_result":
                            continue
                        tool_use_id = block.get("tool_use_id", "")
                        tracked = _legacy_tools.pop(tool_use_id, None)
                        if tracked is None:
                            continue
                        parts = block.get("content", [])
                        if isinstance(parts, str):
                            text = parts
                        else:
                            text = "".join(
                                p.get("text", "") for p in parts
                                if isinstance(p, dict) and p.get("type") == "text"
                            )
                        if text:
                            yield encode_event(
                                phase="result", kind=tracked["kind"],
                                tool_use_id=tool_use_id, tool_name=tracked["tool_name"],
                                content=text[:200_000],
                            )

                # 3) result 이벤트: 델타 스트리밍이 없었던 경우에만 fallback 출력.
                elif evt_type == "result":
                    if streamed_text:
                        continue  # 델타로 이미 출력됨
                    result_text = event.get("result", "")
                    if result_text:
                        combined = text_buffer + result_text
                        for line in combined.splitlines():
                            line = line.strip()
                            if line:
                                yield line
                        text_buffer = ""

        # flush remaining text
        if text_buffer.strip():
            for line in text_buffer.strip().splitlines():
                line = line.strip()
                if line:
                    yield line

        SmartLogger.log("INFO", f"Skill stream done: {skill_name}",
                        category="platform.skill_runner.stream_done",
                        params={"skill": skill_name})

    except (GeneratorExit, asyncio.CancelledError):
        # 클라이언트(SSE) 연결 끊김 → generator가 닫힘. 서브프로세스를 정리하고 재-raise.
        # finally에서 chunks.aclose()(→ 서브프로세스 kill)가 수행되므로 여기서는 로그만.
        SmartLogger.log("WARN", f"Skill stream cancelled (client disconnect): {skill_name}",
                        category="platform.skill_runner.stream_cancelled",
                        params={"skill": skill_name})
        raise
    except Exception as e:
        # str(e)가 빈 예외(e.g. NotImplementedError)도 진단 가능하도록 타입까지 기록.
        SmartLogger.log("ERROR", f"Skill stream error: {skill_name}: {type(e).__name__}: {e}",
                        category="platform.skill_runner.stream_error",
                        params={"skill": skill_name, "error": str(e),
                                "errorType": type(e).__name__})
        yield "PHASE:error"
    finally:
        # 어떤 경로로 종료되든(완료/타임아웃/클라이언트 끊김/예외) 서브프로세스를 확실히 종료.
        # 이게 없으면 claude CLI 서브프로세스가 고아로 남아 누적 → 리소스 고갈.
        # chunks.aclose()가 _stream_process_chunks 의 finally(proc.kill())를 트리거한다.
        if chunks is not None:
            try:
                await chunks.aclose()
            except Exception:
                logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)


def _json_candidates(raw: str):
    """`raw` 안에서 실제로 파싱되는 JSON 값들을 (시작위치, 값, 길이)로 산출한다.

    표준 `JSONDecoder.raw_decode` 를 각 `{`/`[` 위치에서 시도한다. 앞에 어떤
    narration 이 있든 무관하고, 문자열·이스케이프 처리는 파이썬 파서가 정확히 한다.

    직접 만든 균형 스캐너로는 안 된다(실측 PRO-002): 문서 전체를 훑으며 `"` 로
    문자열 안팎을 토글하면, **JSON 앞 narration 의 따옴표 개수가 홀수일 때**
    JSON 시작 시점을 "문자열 내부"로 오인해 중괄호를 전부 무시한다. narration 은
    JSON 이 아니므로 문서 전체를 JSON 문법으로 훑는다는 전제 자체가 틀렸다.
    """
    decoder = json.JSONDecoder()
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch not in "{[":
            i += 1
            continue
        try:
            value, end = decoder.raw_decode(raw, i)
        except ValueError:
            i += 1
            continue
        yield i, value, end - i
        # 성공한 구간은 통째로 건너뛴다 — 내부 조각을 다시 후보로 삼지 않는다.
        i = end


def extract_json_candidates(raw: str) -> list:
    """파싱에 성공한 JSON 값들을 **큰 것부터** 돌려준다.

    `extract_json` 은 가장 큰 하나만 고르는데, 모델이 산출물을 여러 블록으로
    나눠 내면(예: tacticalDiff 와 implementationPlan 을 별도 ```json 블록으로)
    나머지가 통째로 버려진다. 호출자가 "내가 필요한 키를 가진 후보"를 직접
    고를 수 있도록 후보 전체를 노출한다.
    """
    if not raw:
        return []
    found = [(length, value) for _s, value, length in _json_candidates(raw)
             if isinstance(value, (dict, list)) and value]
    found.sort(key=lambda t: t[0], reverse=True)
    return [v for _l, v in found]


def extract_json(raw: str) -> dict | list | None:
    """스킬 stdout 에서 최종 JSON 산출물을 추출한다.

    출력은 narration + 최종 JSON(+ 뒤따르는 요약 문단) 형태다. narration 에도
    중괄호·따옴표·백틱·코드펜스가 섞이므로, 파싱에 성공한 후보 중 **가장 큰 것**을
    고른다. 최종 산출물이 대개 가장 크고, 조각을 정답으로 오인하지 않는다.
    """
    if not raw:
        return None
    best = None
    best_len = 0
    for _start, value, length in _json_candidates(raw):
        if not isinstance(value, (dict, list)) or not value:
            continue
        if length > best_len:
            best, best_len = value, length
    return best
