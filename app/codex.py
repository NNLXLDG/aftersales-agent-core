from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

from app.agent import AgentEvent, SYSTEM_PROMPT, TurnRequest, parse_decision
from app.config import Settings
from app.errors import AgentFailure

logger = logging.getLogger(__name__)
_USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EOF = object()


def resolve_codex_executable(preferred: str) -> str:
    """Resolve Codex from PATH, with a local ChatGPT.app fallback on macOS."""
    found = shutil.which(preferred)
    if found:
        return found
    if preferred == "codex":
        for candidate in (
            Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"),
            Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
        ):
            if candidate.exists():
                return str(candidate)
    return preferred


class AppServerError(AgentFailure):
    pass


@dataclass(frozen=True, slots=True)
class UserRuntime:
    workspace: Path
    codex_home: Path


def ensure_user_runtime(settings: Settings, user_id: str) -> UserRuntime:
    """Create one isolated workspace + CODEX_HOME per user.

    The deterministic backend does not need it, but the real Codex app-server
    is always started with these values, so user A can never resume user B's
    thread or inherit their local files.
    """
    if not _USER_ID_RE.fullmatch(user_id):
        raise ValueError("invalid user id for runtime directory")
    root = settings.codex_user_root / user_id
    workspace = root / "workspace"
    codex_home = root / "codex_home"
    workspace.mkdir(parents=True, exist_ok=True)
    codex_home.mkdir(parents=True, exist_ok=True)

    # Copy the gateway's two SKILL.md files into each CODEX_HOME instead of
    # symlinking the shared tree: Codex writes its own `.system` skills under
    # CODEX_HOME/skills, and that must not contaminate the shared source tree.
    skills_target = codex_home / "skills"
    if skills_target.is_symlink():
        skills_target.unlink()
    skills_target.mkdir(parents=True, exist_ok=True)
    for skill_file in sorted(settings.skills_dir.glob("*/SKILL.md")):
        if any(part.startswith(".") for part in skill_file.relative_to(settings.skills_dir).parts):
            continue
        target_dir = skills_target / skill_file.parent.name
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "SKILL.md"
        if not target.exists() or target.read_bytes() != skill_file.read_bytes():
            shutil.copy2(skill_file, target)
            try:
                target.chmod(0o444)
            except OSError:
                pass
    return UserRuntime(workspace=workspace, codex_home=codex_home)


class CodexAppServerSession:
    """Minimal JSON-RPC client for ``codex app-server --stdio``.

    The client is intentionally per-turn and per-user.  Codex persists threads
    under the process's CODEX_HOME, so a later request resumes the stored
    thread via ``thread/resume``.
    """

    def __init__(self, settings: Settings, user_id: str) -> None:
        self.settings = settings
        self.user_id = user_id
        self.runtime = ensure_user_runtime(settings, user_id)
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._pending: dict[Any, asyncio.Future] = {}
        self._notifications: asyncio.Queue = asyncio.Queue()
        self._next_id = 0
        self._stderr_buf: list[str] = []

    async def __aenter__(self) -> "CodexAppServerSession":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def start(self) -> None:
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.runtime.codex_home)
        # Do not pass SALES_* credentials into the model process unnecessarily.
        executable = resolve_codex_executable(self.settings.codex_bin)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                executable,
                "app-server",
                "--stdio",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self.runtime.workspace),
                env=env,
            )
        except FileNotFoundError as exc:
            raise AppServerError(
                f"Codex executable not found: {self.settings.codex_bin!r}. "
                "Set SALES_CODEX_BIN to the installed codex binary."
            ) from exc
        self._reader_task = asyncio.create_task(self._read_loop(), name="codex-stdout")
        self._stderr_task = asyncio.create_task(self._drain_stderr(), name="codex-stderr")

    async def _drain_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    return
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._stderr_buf.append(text[-500:])
                    if len(self._stderr_buf) > 20:
                        self._stderr_buf = self._stderr_buf[-20:]
                    logger.warning("codex app-server: %s", text)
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
                    if future is not None and not future.done():
                        if "error" in message:
                            future.set_exception(AppServerError(str(message["error"])))
                        else:
                            future.set_result(message["result"])
                elif "method" in message:
                    if "id" in message:
                        # Server initiated approval/UI request.  This gateway
                        # exposes no interactive approval UI; reject it rather
                        # than silently granting extra permission.
                        await self._send(
                            {
                                "jsonrpc": "2.0",
                                "id": message["id"],
                                "error": {"code": -32601, "message": "not supported by gateway"},
                            }
                        )
                    else:
                        await self._notifications.put(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("codex app-server reader failed: %s", exc)
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(AppServerError("codex app-server closed the connection"))
            self._pending.clear()
            await self._notifications.put(_EOF)

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise AppServerError("codex app-server is not running")
        self._proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def request(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        await self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        wait = timeout if timeout is not None else self.settings.codex_timeout_seconds
        try:
            return await asyncio.wait_for(future, timeout=wait)
        except asyncio.TimeoutError as exc:
            self._pending.pop(request_id, None)
            raise AppServerError(f"codex app-server request timed out: {method}") from exc

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        await self._send(message)

    async def initialize(self) -> dict[str, Any]:
        result = await self.request(
            "initialize",
            {
                "clientInfo": {"name": "after-sales-gateway", "version": "0.2.0"},
                "capabilities": {"experimentalApi": False},
            },
        )
        await self.notify("initialized")
        return result

    def _thread_params(self, *, sandbox: str = "read-only") -> dict[str, Any]:
        params: dict[str, Any] = {
            "cwd": str(self.runtime.workspace),
            "approvalPolicy": "never",
            "sandbox": sandbox,
            "developerInstructions": SYSTEM_PROMPT,
            "serviceName": "after-sales-gateway",
        }
        if self.settings.codex_model:
            params["model"] = self.settings.codex_model
        return params

    async def thread_start(self) -> dict[str, Any]:
        result = await self.request("thread/start", self._thread_params(sandbox="read-only"))
        return result

    async def thread_resume(self, thread_id: str) -> dict[str, Any]:
        params = {"threadId": thread_id, **self._thread_params(sandbox="read-only")}
        result = await self.request("thread/resume", params)
        returned = (result or {}).get("thread", {}).get("id")
        if returned != thread_id:
            raise AppServerError("thread/resume returned an unexpected thread id")
        return result

    async def turn_start(self, thread_id: str, prompt: str) -> str:
        result = await self.request(
            "turn/start",
            {
                "threadId": thread_id,
                "input": [{"type": "text", "text": prompt}],
                "cwd": str(self.runtime.workspace),
                "approvalPolicy": "never",
            },
        )
        try:
            return result["turn"]["id"]
        except (KeyError, TypeError) as exc:
            raise AppServerError("turn/start response has no turn id") from exc

    async def next_notification(self) -> dict[str, Any] | None:
        timeout = self.settings.codex_timeout_seconds
        try:
            message = await asyncio.wait_for(self._notifications.get(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise AppServerError("codex app-server turn timed out") from exc
        if message is _EOF:
            detail = (self._stderr_buf[-1] if self._stderr_buf else "no stderr")
            raise AppServerError(f"codex app-server exited unexpectedly: {detail}")
        return message

    async def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        if self._reader_task is not None:
            self._reader_task.cancel()
        if self._stderr_task is not None:
            self._stderr_task.cancel()
        await asyncio.gather(
            *(task for task in (self._reader_task, self._stderr_task) if task is not None),
            return_exceptions=True,
        )
        self._proc = None


class CodexAppServerAgent:
    """Agent backend using real Codex thread/turn/item notifications."""

    name = "codex"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def stream(self, req: TurnRequest) -> AsyncIterator[AgentEvent]:
        from app.agent import build_turn_prompt

        prompt = build_turn_prompt(req)
        async with CodexAppServerSession(self.settings, req.user_id) as session:
            await session.initialize()
            if req.codex_thread_id:
                result = await session.thread_resume(req.codex_thread_id)
            else:
                result = await session.thread_start()
            thread_id = result["thread"]["id"]
            yield AgentEvent("thread", {"codex_thread_id": thread_id})

            turn_id = await session.turn_start(thread_id, prompt)
            accumulated: dict[str, list[str]] = {}
            final_text: str | None = None
            while True:
                message = await session.next_notification()
                assert message is not None
                method = message.get("method")
                params = message.get("params") or {}

                if method == "item/agentMessage/delta":
                    item_id = params.get("itemId", "")
                    accumulated.setdefault(item_id, []).append(params.get("delta", ""))
                    yield AgentEvent("delta", {"text": params.get("delta", "")})
                elif method == "item/completed":
                    item = params.get("item") or {}
                    if item.get("type") == "agentMessage":
                        final_text = item.get("text")
                elif method == "turn/completed":
                    turn = params.get("turn") or {}
                    if turn.get("id") != turn_id:
                        continue
                    status = turn.get("status")
                    if status != "completed":
                        raise AppServerError(f"codex turn ended with status {status!r}")
                    break

            if not final_text:
                # Fall back to the streamed deltas if a final message item was
                # not repeated in the completion payload.
                final_text = "".join("".join(parts) for parts in accumulated.values())
            if not final_text:
                raise AppServerError("codex turn completed without an agent message")
            try:
                decision = parse_decision(final_text)
            except Exception as exc:
                raise AgentFailure(f"could not parse decision from Codex: {exc}") from exc
            yield AgentEvent("decision", {"decision": decision.model_dump(mode="json")})
