from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Self

from app.agent.prompt import DEVELOPER_INSTRUCTIONS
from app.agent.schemas import (
    AgentErrorKind,
    AgentRuntimeError,
    AgentRuntimeEvent,
    AgentTurnContext,
    AgentTurnProposal,
    proposal_output_schema,
)
from app.config import Settings

logger = logging.getLogger(__name__)

_USER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_RATE_LIMIT_TEXT = re.compile(
    r"(?i)(\b429\b|rate[\s_-]*limit|too many requests|throttl|限流|请求过多)"
)
_TIMEOUT_TEXT = re.compile(r"(?i)(timed out|timeout|deadline exceeded|超时)")
_OUTPUT_TEXT = re.compile(
    r"(?i)(structured output|output schema|outputschema|invalid json|json schema|"
    r"schema validation|failed to parse|结构错误|输出格式)"
)
_OUTPUT_SCHEMA = proposal_output_schema()
_MACOS_CODEX_CANDIDATES = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
)


def resolve_codex_executable(preferred: str) -> str:
    found = shutil.which(preferred)
    if found:
        return found
    if preferred == "codex":
        for candidate in _MACOS_CODEX_CANDIDATES:
            if Path(candidate).exists():
                return candidate
    return preferred


class CodexProtocolError(Exception):
    pass


class CodexRpcError(CodexProtocolError):
    def __init__(self, payload: Any, message: str) -> None:
        super().__init__(message)
        self.payload = payload
        self.message = message


class CodexSessionClosed(CodexProtocolError):
    pass


class CodexRequestTimeout(TimeoutError):
    pass


def _http_status(error_info: Any) -> int | None:
    if not isinstance(error_info, dict):
        return None
    for value in error_info.values():
        if isinstance(value, dict) and value.get("httpStatusCode") is not None:
            try:
                return int(value["httpStatusCode"])
            except (TypeError, ValueError):
                return None
    return None


def _error_name(error_info: Any) -> str | None:
    if isinstance(error_info, str):
        return error_info
    if isinstance(error_info, dict) and len(error_info) == 1:
        return str(next(iter(error_info)))
    return None


def classify_codex_error(
    error_info: Any,
    message: str,
    *,
    code: str | None = None,
) -> AgentRuntimeError:
    """Map Codex error details to the retry classes confirmed for the product."""

    name = _error_name(error_info)
    status = _http_status(error_info)
    text = message or ""
    if name == "rateLimitExceeded" or status == 429 or _RATE_LIMIT_TEXT.search(text):
        return AgentRuntimeError(
            AgentErrorKind.RATE_LIMITED,
            "模型请求被限流",
            code="rateLimitExceeded",
        )
    if status in {408, 504} or _TIMEOUT_TEXT.search(text):
        return AgentRuntimeError(
            AgentErrorKind.TIMEOUT,
            "模型响应超时",
            code="timeout",
        )
    if _OUTPUT_TEXT.search(text):
        return AgentRuntimeError(
            AgentErrorKind.INVALID_OUTPUT,
            "模型输出结构不合法",
            code="invalid_output",
        )
    return AgentRuntimeError(
        AgentErrorKind.PROVIDER_ERROR,
        "模型调用失败",
        code=code or name or "provider_error",
    )


class CodexAppServerSession:
    """Minimal JSON-RPC client for ``codex app-server --stdio``."""

    def __init__(
        self,
        *,
        executable: str,
        workspace: Path,
        codex_home: Path,
        api_key: str | None,
        api_key_env: str = "MODEL_API_KEY",
    ) -> None:
        self.executable = executable
        self.workspace = workspace
        self.codex_home = codex_home
        self.api_key = api_key
        self.api_key_env = api_key_env
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._pending: dict[Any, asyncio.Future] = {}
        self._events: asyncio.Queue[tuple[str, dict[str, Any] | None]] = asyncio.Queue()
        self._next_id = 0
        self._stderr: list[str] = []
        self._closed = False

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def start(self) -> None:
        env = {key: value for key, value in os.environ.items() if not key.startswith("AFTERSALES_")}
        env.pop(self.api_key_env, None)
        env.pop("DEEPSEEK_API_KEY", None)
        env["CODEX_HOME"] = str(self.codex_home)
        if self.api_key:
            env[self.api_key_env] = self.api_key
        try:
            self._proc = await asyncio.create_subprocess_exec(
                self.executable,
                "app-server",
                "--stdio",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self.workspace),
                env=env,
            )
        except FileNotFoundError as exc:
            raise CodexProtocolError(f"Codex executable not found: {self.executable}") from exc
        self._reader_task = asyncio.create_task(self._read_loop(), name="codex-stdout")
        self._stderr_task = asyncio.create_task(self._drain_stderr(), name="codex-stderr")

    async def _drain_stderr(self) -> None:
        if self._proc is None or self._proc.stderr is None:
            return
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    return
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._stderr.append(text[-500:])
                    if len(self._stderr) > 20:
                        self._stderr = self._stderr[-20:]
        except asyncio.CancelledError:
            return

    async def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line.decode("utf-8"))
                except json.JSONDecodeError:
                    logger.warning("ignoring non-JSON line from codex app-server")
                    continue
                if "id" in message and ("result" in message or "error" in message):
                    future = self._pending.pop(message["id"], None)
                    if future is None or future.done():
                        continue
                    if "error" in message:
                        payload = message["error"]
                        text = payload.get("message") if isinstance(payload, dict) else str(payload)
                        future.set_exception(CodexRpcError(payload, str(text)))
                    else:
                        future.set_result(message["result"])
                elif "method" in message:
                    kind = "request" if "id" in message else "notification"
                    await self._events.put((kind, message))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("codex app-server reader failed")
        finally:
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(
                        CodexSessionClosed("codex app-server closed the connection")
                    )
            self._pending.clear()
            await self._events.put(("eof", None))

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or self._closed:
            raise CodexSessionClosed("codex app-server is not running")
        try:
            self._proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise CodexSessionClosed("codex app-server stdin closed") from exc

    async def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
    ) -> Any:
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            )
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError as exc:
            self._pending.pop(request_id, None)
            raise CodexRequestTimeout(f"codex request timed out: {method}") from exc
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        await self._send(message)

    async def initialize(self, *, timeout: float) -> None:
        await self.request(
            "initialize",
            {
                "clientInfo": {"name": "after-sales-agent", "version": "0.2.0"},
                # Dynamic read-only tools are gated behind experimentalApi.
                "capabilities": {"experimentalApi": True},
            },
            timeout=timeout,
        )
        await self.notify("initialized")

    async def thread_start(
        self,
        *,
        developer_instructions: str,
        dynamic_tools: list[dict[str, Any]],
        model: str | None,
        timeout: float,
    ) -> str:
        params: dict[str, Any] = {
            "cwd": str(self.workspace),
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "developerInstructions": developer_instructions,
            "serviceName": "after-sales-gateway",
            "dynamicTools": dynamic_tools,
        }
        if model:
            params["model"] = model
        result = await self.request("thread/start", params, timeout=timeout)
        thread_id = (result or {}).get("thread", {}).get("id")
        if not isinstance(thread_id, str) or not thread_id:
            raise CodexProtocolError("thread/start returned no thread id")
        return thread_id

    async def thread_resume(
        self,
        thread_id: str,
        *,
        developer_instructions: str,
        model: str | None,
        timeout: float,
    ) -> str:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "cwd": str(self.workspace),
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "developerInstructions": developer_instructions,
        }
        if model:
            params["model"] = model
        result = await self.request("thread/resume", params, timeout=timeout)
        returned = (result or {}).get("thread", {}).get("id")
        if returned != thread_id:
            raise CodexProtocolError("thread/resume returned an unexpected thread id")
        return thread_id

    async def turn_start(
        self,
        thread_id: str,
        *,
        prompt: str,
        output_schema: dict[str, Any],
        client_user_message_id: str,
        timeout: float,
    ) -> str:
        result = await self.request(
            "turn/start",
            {
                "threadId": thread_id,
                "cwd": str(self.workspace),
                "approvalPolicy": "never",
                "input": [{"type": "text", "text": prompt}],
                "outputSchema": output_schema,
                "clientUserMessageId": client_user_message_id,
            },
            timeout=timeout,
        )
        turn_id = (result or {}).get("turn", {}).get("id")
        if not isinstance(turn_id, str) or not turn_id:
            raise CodexProtocolError("turn/start returned no turn id")
        return turn_id

    async def next_event(self, *, timeout: float) -> tuple[str, dict[str, Any] | None]:
        try:
            return await asyncio.wait_for(self._events.get(), timeout=timeout)
        except TimeoutError as exc:
            raise CodexRequestTimeout("codex event wait timed out") from exc

    async def send_result(self, request_id: Any, result: dict[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    async def send_error(self, request_id: Any, code: int, message: str) -> None:
        await self._send(
            {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
        )

    async def close(self) -> None:
        self._closed = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                task.cancel()
        await asyncio.gather(
            *(task for task in (self._reader_task, self._stderr_task) if task is not None),
            return_exceptions=True,
        )
        self._proc = None


def _thread_unavailable(exc: CodexRpcError) -> bool:
    text = (exc.message or "").lower()
    return any(
        marker in text
        for marker in (
            "no rollout found",
            "thread not found",
            "no such thread",
            "unknown thread",
        )
    )


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise CodexRequestTimeout("codex turn deadline exceeded")
    return seconds


def _parse_proposal(text: str) -> AgentTurnProposal:
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", candidate)
        candidate = re.sub(r"\s*```$", "", candidate)
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("agent message did not contain a JSON object")
        data = json.loads(candidate[start : end + 1])
    if not isinstance(data, dict):
        raise TypeError("agent message must be a JSON object")
    return AgentTurnProposal.model_validate(data)


class CodexRuntime:
    name = "codex"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.executable = resolve_codex_executable(settings.codex_bin)
        self.workspace_root = Path(settings.codex_workspace_root)
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.codex_home = Path(settings.codex_home)
        self.timeout = settings.codex_timeout_seconds
        self.provider = settings.model_provider
        self.provider_name = settings.model_provider_name or self.provider
        self.model = settings.model_name
        self.api_key_env = settings.model_api_key_env
        self.api_key = (
            settings.model_api_key.get_secret_value()
            if settings.model_api_key is not None
            else None
        )
        self._write_codex_config()

    def _write_codex_config(self) -> None:
        """Keep the Agent's CODEX_HOME isolated from the user's own Codex config."""

        self.codex_home.mkdir(parents=True, exist_ok=True, mode=0o700)
        content = (
            f"model = {json.dumps(self.model)}\n"
            f"model_provider = {json.dumps(self.provider)}\n"
            'forced_login_method = "api"\n\n'
            f"[model_providers.{self.provider}]\n"
            f"name = {json.dumps(self.provider_name)}\n"
            f"base_url = {json.dumps(self.settings.model_base_url)}\n"
            'wire_api = "responses"\n'
            f"env_key = {json.dumps(self.api_key_env)}\n\n"
            "[features]\n"
            # Codex is used only as the reasoning loop. The Agent's tool
            # surface must remain the four gateway-owned read-only tools.
            "shell_tool = false\n"
            "unified_exec = false\n"
            "view_image = false\n"
            "web_search = false\n"
            "web_search_request = false\n"
            "web_search_cached = false\n"
            "standalone_web_search = false\n"
            "apps = false\n"
            "plugins = false\n"
            "remote_plugin = false\n"
            "computer_use = false\n"
            "browser_use = false\n"
            "browser_use_external = false\n"
            "multi_agent = false\n"
            "goals = false\n"
            "code_mode = false\n"
            "code_mode_host = false\n"
        )
        path = self.codex_home / "config.toml"
        try:
            existing = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            existing = None
        if existing != content:
            path.write_text(content, encoding="utf-8")
            try:
                path.chmod(0o600)
            except OSError:
                pass

    def _workspace(self, user_id: str) -> Path:
        if not _USER_ID.match(user_id):
            raise AgentRuntimeError(
                AgentErrorKind.PROVIDER_ERROR,
                "非法的用户标识",
                code="invalid_user_id",
            )
        workspace = self.workspace_root / user_id / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        return workspace

    async def _handle_request(
        self,
        *,
        session: CodexAppServerSession,
        context: AgentTurnContext,
        message: dict[str, Any],
        thread_id: str,
        turn_id: str,
        deadline: float,
    ) -> list[AgentRuntimeEvent]:
        request_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}
        if method != "item/tool/call":
            await session.send_error(
                request_id,
                -32601,
                "gateway does not support this server request",
            )
            return []

        if params.get("threadId") != thread_id or params.get("turnId") != turn_id:
            await session.send_error(request_id, -32602, "wrong thread or turn")
            return []

        tool = str(params.get("tool") or "")
        call_id = str(params.get("callId") or "")
        arguments = params.get("arguments")
        events = [
            AgentRuntimeEvent(
                "tool.started",
                {"name": tool, "call_id": call_id},
            )
        ]
        try:
            result = await asyncio.wait_for(
                context.tool_gateway.execute(
                    tool,
                    arguments,
                    call_id=call_id,
                ),
                timeout=_remaining(deadline),
            )
        except TimeoutError as exc:
            raise CodexRequestTimeout("tool execution timed out") from exc

        if result.success:
            await session.send_result(
                request_id,
                {
                    "success": True,
                    "structuredContent": result.structured_content or {},
                },
            )
            events.append(
                AgentRuntimeEvent(
                    "tool.completed",
                    {"name": tool, "call_id": call_id, "status": "success"},
                )
            )
        else:
            await session.send_result(
                request_id,
                {
                    "success": False,
                    "errorMessage": result.error_message or "工具调用失败",
                },
            )
            events.append(
                AgentRuntimeEvent(
                    "tool.completed",
                    {"name": tool, "call_id": call_id, "status": "error"},
                )
            )
        return events

    async def stream_turn(self, context: AgentTurnContext) -> AsyncIterator[AgentRuntimeEvent]:
        if not self.api_key:
            raise AgentRuntimeError(
                AgentErrorKind.PROVIDER_ERROR,
                f"Model provider API key is not configured ({self.provider})",
                code="missing_model_api_key",
            )
        workspace = self._workspace(context.user_id)
        session = CodexAppServerSession(
            executable=self.executable,
            workspace=workspace,
            codex_home=self.codex_home,
            api_key=self.api_key,
            api_key_env=self.api_key_env,
        )
        turn_id: str | None = None
        thread_id: str | None = None
        final_text: str | None = None
        deltas: dict[str, list[str]] = {}
        last_event_error: dict[str, Any] | None = None
        turn_completed: dict[str, Any] | None = None

        try:
            # Do not race process creation against the model timeout: a
            # cancelled spawn can leak a child process. The timeout applies to
            # initialization and the model turn after the process is up.
            await session.start()
            deadline = time.monotonic() + self.timeout
            await session.initialize(timeout=_remaining(deadline))
            resumed = False
            if context.codex_thread_id:
                try:
                    thread_id = await session.thread_resume(
                        context.codex_thread_id,
                        developer_instructions=DEVELOPER_INSTRUCTIONS,
                        model=self.model,
                        timeout=_remaining(deadline),
                    )
                    resumed = True
                except CodexRpcError as exc:
                    if not _thread_unavailable(exc):
                        raise
                    logger.warning("stored Codex thread is unavailable; rebuilding context")
            if thread_id is None:
                thread_id = await session.thread_start(
                    developer_instructions=DEVELOPER_INSTRUCTIONS,
                    dynamic_tools=context.tool_specs,
                    model=self.model,
                    timeout=_remaining(deadline),
                )
                resumed = False
            yield AgentRuntimeEvent(
                "thread",
                {
                    "codex_thread_id": thread_id,
                    "resumed": resumed,
                    "workspace": str(workspace),
                },
            )
            turn_id = await session.turn_start(
                thread_id,
                prompt=context.prompt,
                output_schema=_OUTPUT_SCHEMA,
                client_user_message_id=context.turn_id,
                timeout=_remaining(deadline),
            )

            while True:
                kind, message = await session.next_event(timeout=_remaining(deadline))
                if kind == "eof":
                    detail = self._stderr_detail(session)
                    raise CodexSessionClosed(f"codex app-server exited unexpectedly{detail}")
                if kind == "request":
                    assert message is not None
                    for event in await self._handle_request(
                        session=session,
                        context=context,
                        message=message,
                        thread_id=thread_id,
                        turn_id=turn_id,
                        deadline=deadline,
                    ):
                        yield event
                    continue
                notification = message or {}
                method = notification.get("method")
                params = notification.get("params") or {}
                if method == "item/agentMessage/delta":
                    item_id = str(params.get("itemId") or "")
                    deltas.setdefault(item_id, []).append(str(params.get("delta") or ""))
                elif method == "item/completed":
                    item = params.get("item") or {}
                    if item.get("type") == "agentMessage":
                        text = item.get("text")
                        if isinstance(text, str):
                            final_text = text
                elif method == "error":
                    error = params.get("error")
                    if isinstance(error, dict):
                        last_event_error = error
                elif method == "turn/completed":
                    turn = params.get("turn") or {}
                    if turn.get("id") == turn_id:
                        turn_completed = turn
                        break

            assert turn_completed is not None
            status = turn_completed.get("status")
            if status != "completed":
                turn_error = turn_completed.get("error") or last_event_error or {}
                message_text = str(
                    turn_error.get("message") if isinstance(turn_error, dict) else turn_error
                )
                raise classify_codex_error(
                    turn_error.get("codexErrorInfo") if isinstance(turn_error, dict) else None,
                    message_text,
                    code=str(status or "provider_error"),
                )
            if not final_text:
                final_text = "".join("".join(parts) for parts in deltas.values() if parts)
            if not final_text:
                raise AgentRuntimeError(
                    AgentErrorKind.INVALID_OUTPUT,
                    "模型没有返回最终消息",
                    code="empty_output",
                )
            try:
                proposal = _parse_proposal(final_text)
            except Exception as exc:
                logger.warning("could not parse agent proposal: %s", exc)
                raise AgentRuntimeError(
                    AgentErrorKind.INVALID_OUTPUT,
                    "模型输出不是合法提案",
                    code="invalid_output",
                ) from exc
            yield AgentRuntimeEvent("proposal", {"proposal": proposal})
        except AgentRuntimeError:
            raise
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            raise AgentRuntimeError(
                AgentErrorKind.TIMEOUT,
                "模型响应超时",
                code="timeout",
            ) from exc
        except CodexRpcError as exc:
            raise classify_codex_error(None, exc.message) from exc
        except CodexProtocolError as exc:
            if "exited unexpectedly" in str(exc) or "not found" in str(exc):
                logger.warning("codex process failure: %s", exc)
            raise AgentRuntimeError(
                AgentErrorKind.PROVIDER_ERROR,
                "模型服务不可用",
                code="provider_error",
            ) from exc
        except Exception as exc:
            logger.exception("unexpected Codex runtime failure")
            raise AgentRuntimeError(
                AgentErrorKind.PROVIDER_ERROR,
                "模型服务不可用",
                code="provider_error",
            ) from exc
        finally:
            await session.close()

    @staticmethod
    def _stderr_detail(session: CodexAppServerSession) -> str:
        if not session._stderr:
            return ""
        return f" ({session._stderr[-1]})"
