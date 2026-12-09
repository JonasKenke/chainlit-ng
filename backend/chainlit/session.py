import asyncio
import json
import mimetypes
import re
import shutil
import threading
import uuid
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Deque,
    Dict,
    List,
    Literal,
    Optional,
    Union,
)

import aiofiles
from starlette.requests import Request

from chainlit.logger import logger
from chainlit.types import AskFileSpec, FileReference

if TYPE_CHECKING:
    from mcp import ClientSession

    from chainlit.config import ChainlitConfig
    from chainlit.mode import Mode
    from chainlit.types import FileDict, ThreadDict
    from chainlit.user import PersistedUser, User

_CLOSE_TIMEOUT = 10.0  # seconds to wait for a background MCP task to finish


async def stop_mcp_task(
    task: asyncio.Task, stop_event: asyncio.Event, name: str
) -> None:
    """Signal an MCP background task to shut down and wait for it.

    Extracted from ``McpSession.close`` so other callers (the ``/mcp``
    connect handler in ``server.py``, for its failure paths) can reuse the
    same bounded wait-then-cancel behaviour instead of an ad-hoc
    ``await task``. The discriminator for what to do is always "is the task
    done", not "did the wait raise" — cancelling a task that is merely slow
    to close is what actually unsticks a hang: a ``CancelledError`` raised
    inside ``initialize()`` is caught by the runner's ``except BaseException``
    and its ``finally: await exit_stack.aclose()`` tears down the transport
    (and reaps any stdio subprocess) regardless of why the task was still
    running.
    """
    stop_event.set()
    try:
        await asyncio.wait_for(task, timeout=_CLOSE_TIMEOUT)
    except asyncio.TimeoutError:
        logger.warning(
            "MCP session %r did not shut down within %.1fs — cancelling",
            name,
            _CLOSE_TIMEOUT,
        )
        task.cancel()
        try:
            await task
        except BaseException:
            pass
    except asyncio.CancelledError:
        pass
    except BaseException:
        logger.debug("Error while closing MCP session %r", name, exc_info=True)


@dataclass
class McpSession:
    """Lifecycle wrapper for a single MCP connection.

    Each MCP connection is run inside its own ``asyncio.Task``.  That task
    creates the ``AsyncExitStack``, enters all context managers (transport,
    ``ClientSession``), calls ``initialize()``, and then blocks on
    ``stop_event.wait()``.  When the event is set the task wakes up and
    closes the exit stack **in the same task** that opened it, avoiding
    the cross-task cancel-scope corruption described in
    https://github.com/Chainlit/chainlit/issues/2182.

    Original solution by @nigiva:
    https://github.com/Chainlit/chainlit/issues/2182#issuecomment-2840283194
    """

    name: str
    client: "ClientSession"
    task: asyncio.Task
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    # Canonical key of the server this session authenticated against, if any.
    # DELETE /mcp uses it to forget the per-user credential.
    oauth_server_key: Optional[str] = None

    async def close(self) -> None:
        """Signal the background task to shut down and wait for it."""
        await stop_mcp_task(self.task, self.stop_event, self.name)

    # Backward-compatible tuple unpacking.
    # The original Chainlit format is ``(ClientSession, AsyncExitStack)``.
    # Code that does ``client, _ = mcp_sessions[name]`` will get the
    # ``ClientSession`` and a safe sentinel (not the real exit stack,
    # which must only be closed by the owning background task).
    def __iter__(self):
        return iter((self.client, self))


ClientType = Literal["webapp", "copilot", "teams", "slack", "discord"]


class JSONEncoderIgnoreNonSerializable(json.JSONEncoder):
    def default(self, o):
        try:
            return super().default(o)
        except TypeError:
            return None


def clean_metadata(metadata: Dict, max_size: int = 1048576):
    cleaned_metadata = json.loads(
        json.dumps(metadata, cls=JSONEncoderIgnoreNonSerializable, ensure_ascii=False)
    )

    metadata_size = len(json.dumps(cleaned_metadata).encode("utf-8"))
    if metadata_size > max_size:
        # Redact the metadata if it exceeds the maximum size
        cleaned_metadata = {
            "message": f"Metadata size exceeds the limit of {max_size} bytes. Redacted."
        }

    return cleaned_metadata


_SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}")
_THREAD_ID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def is_valid_session_id(session_id: Any) -> bool:
    """Whether the id is safe to use as a single path component."""
    return isinstance(session_id, str) and bool(
        _SESSION_ID_PATTERN.fullmatch(session_id)
    )


def is_valid_thread_id(thread_id: Any) -> bool:
    """Whether the id is a canonical UUID thread id."""
    return isinstance(thread_id, str) and bool(_THREAD_ID_PATTERN.fullmatch(thread_id))


class BaseSession:
    """Base object."""

    thread_id_to_resume: Optional[str] = None
    client_type: ClientType
    config: Optional["ChainlitConfig"]
    raise_callback_errors: bool
    current_task: Optional[asyncio.Task] = None
    chat_started: bool = False
    # Server-generated identity of this session instance. A reconnect reuses
    # the object (and this token); a new session with the same client id does
    # not.
    generation: str
    auth_invalid: bool
    auth_watchdog_task: Optional[asyncio.Task]

    def __init__(
        self,
        # Id of the session
        id: str,
        client_type: ClientType,
        # Thread id
        thread_id: Optional[str],
        # Logged-in user information
        user: Optional[Union["User", "PersistedUser"]],
        # Logged-in user token
        token: Optional[str],
        # User specific environment variables. Empty if no user environment variables are required.
        user_env: Optional[Dict[str, str]],
        # WSGI environment variables for the connection request
        environ: Optional[dict[str, Any]] = None,
        # Chat profile selected before the session was created
        chat_profile: Optional[str] = None,
    ):
        if thread_id:
            self.thread_id_to_resume = thread_id
        self.thread_id = thread_id or str(uuid.uuid4())
        self.user = user
        self.client_type = client_type
        self.token = token
        self.has_first_interaction = False
        self.chat_started = False
        self.auth_invalid = False
        self.auth_watchdog_task = None
        self.user_env = user_env or {}
        self.environ = environ or {}
        self.chat_profile = chat_profile
        self.config = None
        self.raise_callback_errors = False

        self.files: Dict[str, FileDict] = {}
        self.files_spec: Dict[str, AskFileSpec] = {}
        # Upload counts keyed by ask_parent_id; None counts spontaneous uploads.
        self.uploaded_file_counts: Dict[Optional[str], int] = {}

        self.id = id
        self.generation = uuid.uuid4().hex

        self.chat_settings: Dict[str, Any] = {}
        self.modes: list[Mode] = []
        self.mode_values: Dict[str, str] = {}

    @property
    def request(self) -> Optional[Request]:
        """Return the HTTP request view of the connection, if there is one.

        For websocket sessions this is the handshake that opened the transport,
        not the browser page URL. It reflects the latest handshake after a
        reconnect. ``environ`` remains the raw source and is not modified.

        WebSocket scopes are normalized to an HTTP ``GET`` view (``ws`` ->
        ``http``, ``wss`` -> ``https``). The request body and form are
        unavailable because there is no receive channel; reading them raises
        ``RuntimeError``.

        App code should normally use ``cl.request()``, which falls back to the
        live HTTP request in plain HTTP routes.
        """
        scope = self.environ.get("asgi.scope")
        if scope is None:
            return None

        http_scope = dict(scope)
        http_scope["type"] = "http"
        http_scope["method"] = "GET"
        if http_scope.get("scheme") == "ws":
            http_scope["scheme"] = "http"
        elif http_scope.get("scheme") == "wss":
            http_scope["scheme"] = "https"

        return Request(http_scope)

    @property
    def files_dir(self):
        from chainlit.config import FILES_DIRECTORY

        # The id ends up in a path that is removed recursively on delete.
        if not is_valid_session_id(self.id):
            raise ValueError("Invalid session id")

        return FILES_DIRECTORY / self.id

    async def persist_file(
        self,
        name: str,
        mime: str,
        path: Optional[str] = None,
        content: Optional[Union[bytes, str]] = None,
        fileobj: Optional[Any] = None,
        max_bytes: Optional[int] = None,
    ) -> FileReference:
        if not path and content is None and fileobj is None:
            raise ValueError(
                "Either path or content must be provided to persist a file"
            )

        from chainlit.config import FILES_DIRECTORY

        files_dir = self.files_dir
        resolved_root = FILES_DIRECTORY.resolve()
        if files_dir.is_symlink() or resolved_root not in files_dir.resolve().parents:
            raise ValueError("Invalid session directory")

        files_dir.mkdir(exist_ok=True)

        # Re-check after creation and before opening the generated file path.
        if files_dir.is_symlink() or resolved_root not in files_dir.resolve().parents:
            raise ValueError("Invalid session directory")

        file_id = str(uuid.uuid4())

        file_path = files_dir / file_id

        file_extension = mimetypes.guess_extension(mime)

        if file_extension:
            file_path = file_path.with_suffix(file_extension)

        if resolved_root not in file_path.resolve().parents:
            raise ValueError("Invalid file path")

        try:
            if path:
                # Copy in bounded chunks so path-based persistence has the
                # same actual-byte cap as streamed uploads.
                written = 0
                async with (
                    aiofiles.open(path, "rb") as src,
                    aiofiles.open(file_path, "wb") as dst,
                ):
                    while chunk := await src.read(1024 * 1024):
                        written += len(chunk)
                        if max_bytes is not None and written > max_bytes:
                            raise ValueError("File size too large")
                        await dst.write(chunk)
            elif content is not None:
                if isinstance(content, str):
                    content = content.encode("utf-8")
                if max_bytes is not None and len(content) > max_bytes:
                    raise ValueError("File size too large")
                async with aiofiles.open(file_path, "wb") as buffer:
                    await buffer.write(content)
            elif fileobj is not None:
                written = 0

                async def chunks():
                    if hasattr(fileobj, "read"):
                        while chunk := await asyncio.to_thread(
                            fileobj.read, 1024 * 1024
                        ):
                            yield chunk
                    else:
                        async for chunk in fileobj:
                            yield chunk

                async with aiofiles.open(file_path, "wb") as buffer:
                    async for chunk in chunks():
                        written += len(chunk)
                        if max_bytes is not None and written > max_bytes:
                            raise ValueError("File size too large")
                        await buffer.write(chunk)
        except BaseException:
            file_path.unlink(missing_ok=True)
            raise

        file_size = file_path.stat().st_size
        if max_bytes is not None and file_size > max_bytes:
            file_path.unlink(missing_ok=True)
            raise ValueError("File size too large")
        # Store the file content in memory
        self.files[file_id] = {
            "id": file_id,
            "path": file_path,
            "name": name,
            "type": mime,
            "size": file_size,
        }

        return {"id": file_id}

    def to_persistable(self) -> Dict:
        from chainlit.config import config
        from chainlit.user_session import user_sessions

        user_session = user_sessions.get(self.id) or {}  # type: Dict
        user_session["chat_settings"] = self.chat_settings
        user_session["chat_profile"] = self.chat_profile
        user_session["client_type"] = self.client_type

        # Check config setting for whether to persist user environment variables
        user_session_copy = user_session.copy()
        if not config.project.persist_user_env:
            # Remove user environment variables (API keys) before persisting to database
            user_session_copy["env"] = {}

        metadata = clean_metadata(user_session_copy)
        return metadata


class HTTPSession(BaseSession):
    """Internal HTTP session object. Used to consume Chainlit through API (no websocket)."""

    def __init__(
        self,
        # Id of the session
        id: str,
        client_type: ClientType,
        # Thread id
        thread_id: Optional[str] = None,
        # Logged-in user information
        user: Optional[Union["User", "PersistedUser"]] = None,
        # Logged-in user token
        token: Optional[str] = None,
        user_env: Optional[Dict[str, str]] = None,
        # WSGI environment variables for the connection request
        environ: Optional[dict[str, Any]] = None,
    ):
        super().__init__(
            id=id,
            thread_id=thread_id,
            user=user,
            token=token,
            client_type=client_type,
            user_env=user_env,
            environ=environ,
        )

    async def delete(self):
        """Delete the session."""
        if self.files_dir.is_dir():
            shutil.rmtree(self.files_dir)


ThreadQueue = Deque[tuple[Callable, object, tuple, Dict]]


class WebsocketSession(BaseSession):
    """Internal web socket session object.

    A socket id is an ephemeral id that can't be used as a session id
    (as it is for instance regenerated after each reconnection).

    The Session object store an internal mapping between socket id and
    a server generated session id, allowing to persists session
    between socket reconnection but also retrieving a session by
    socket id for convenience.
    """

    to_clear: bool = False
    unavailable_chat_profile: str | None = None

    mcp_sessions: dict[str, McpSession]
    # In-flight OAuth connects, keyed by connection name. They are cancelled
    # before a new attempt for the same name and when the session ends.
    mcp_oauth_tasks: dict[str, asyncio.Task]
    # Connect attempts reserve a name before any transport await. Counts allow
    # concurrent same-name replacements to share one slot safely.
    mcp_reservations: dict[str, int]

    def __init__(
        self,
        # Id from the session cookie
        id: str,
        # Associated socket id
        socket_id: str,
        # Function to emit to the client
        emit: Callable[[str, Any], None],
        # Function to emit to the client and wait for a response
        emit_call: Callable[[Literal["ask", "call_fn"], Any, Optional[int]], Any],
        # User specific environment variables. Empty if no user environment variables are required.
        user_env: Dict[str, str],
        client_type: ClientType,
        # WSGI environment variables for the connection request
        environ: Optional[dict[str, Any]] = None,
        # Thread id
        thread_id: Optional[str] = None,
        # Logged-in user information
        user: Optional[Union["User", "PersistedUser"]] = None,
        # Logged-in user token
        token: Optional[str] = None,
        # Chat profile selected before the session was created
        chat_profile: Optional[str] = None,
    ):
        super().__init__(
            id=id,
            thread_id=thread_id,
            user=user,
            token=token,
            user_env=user_env,
            client_type=client_type,
            chat_profile=chat_profile,
            environ=environ,
        )

        self.socket_id = socket_id
        self.emit_call = emit_call
        self.emit = emit

        self.restored = False
        self._thread_resume_lock = asyncio.Lock()
        self._resumed_thread: Optional[ThreadDict] = None

        self.thread_queues: Dict[str, ThreadQueue] = {}
        self.mcp_sessions = {}
        self.mcp_oauth_tasks = {}
        self.mcp_reservations = {}
        # Serialize user turns and keep every owned task so stop/disconnect
        # can cancel the whole fan-out, not only the newest pointer.
        self.run_lock = asyncio.Lock()
        self.run_tasks: set[asyncio.Task] = set()
        self.audio_lock = asyncio.Lock()
        self.audio_tasks: set[asyncio.Task] = set()
        self.startup_tasks: set[asyncio.Task] = set()
        self.processed_message_ids: set[str] = set()
        self.thread_deleted = False

        match = (
            re.match(
                r"^\s*([a-zA-Z0-9-]+)", environ.get("HTTP_ACCEPT_LANGUAGE", "en-US")
            )
            if environ
            else None
        )
        self.language = match.group(1) if match else "en-US"

        self.config: ChainlitConfig = self.get_config()

        ws_sessions_id[self.id] = self
        ws_sessions_sid[socket_id] = self

    def get_config(self) -> "ChainlitConfig":
        """
        Return the config for this session: overridden if chat profile exists and has overrides, else global config.
        """
        from chainlit.config import config as global_config

        chat_profile = getattr(self, "chat_profile", None)
        # If no chat profile, always fallback to global config
        if not chat_profile:
            return global_config
        # If already computed, use self.config
        if hasattr(self, "config") and self.config:
            return self.config
        # Try to compute overrides
        cfg = global_config
        if global_config.code.set_chat_profiles:
            try:
                # The callback is async but get_config is sync and may run
                # inside a running loop; resolve it on a fresh thread/loop.
                outcome: dict = {}

                def _resolve() -> None:
                    try:
                        outcome["profiles"] = asyncio.run(
                            global_config.code.set_chat_profiles(
                                self.user, self.language
                            )
                        )
                    except BaseException as exc:  # re-raised below
                        outcome["error"] = exc

                thread = threading.Thread(target=_resolve)
                thread.start()
                thread.join()
                if "error" in outcome:
                    raise outcome["error"]
                profiles = outcome["profiles"]
                current_profile = next(
                    (p for p in profiles if p.name == chat_profile), None
                )
                if current_profile and getattr(
                    current_profile, "config_overrides", None
                ):
                    cfg = global_config.with_overrides(current_profile.config_overrides)
            except Exception:
                # set_chat_profiles raised, or the profile's overrides are
                # invalid: refuse rather than run without the profile's
                # restrictions (fail closed, like the socket connect path).
                logger.exception("Could not resolve the chat profile's config.")
                raise ConnectionRefusedError(
                    "invalid chat profile configuration"
                ) from None
        self.config = cfg
        return cfg

    def restore(self, new_socket_id: str):
        """Associate a new socket id to the session."""
        ws_sessions_sid.pop(self.socket_id, None)
        ws_sessions_sid[new_socket_id] = self
        self.socket_id = new_socket_id
        self.restored = True

    def swap_mcp_session(
        self, name: str, new_session: McpSession
    ) -> Optional[McpSession]:
        """Atomically replace the MCP session stored under ``name`` and
        return whichever session was displaced (``None`` if there wasn't
        one).

        This is a plain, ``await``-free dict pop-then-insert. That's the
        point: asyncio only ever switches between coroutines at an ``await``
        (or task-boundary) point, so a synchronous block like this one can
        never be interleaved with another coroutine's synchronous block --
        it's atomic for free, no ``asyncio.Lock`` required.

        This closes a race between two concurrent ``POST /mcp`` reconnects
        for the same name: previously the connect handler did a separate
        "check if present" / "pop" / (``await`` on ``on_mcp_disconnect`` and
        ``close()``) / "store" sequence, with real ``await`` points sitting
        between the check and the store. A second concurrent reconnect could
        see the name already popped (skip eviction) and then have its own
        freshly stored session silently overwritten once the first request
        resumed and stored unconditionally -- orphaning the second session's
        background task (a live stdio subprocess or open HTTP/SSE client)
        forever, since it was never reachable from ``mcp_sessions`` again.

        Callers are still responsible for tearing down the returned session
        (``on_mcp_disconnect`` callback + ``close()``/``stop_mcp_task``) --
        this method only makes the dict swap itself race-free.
        """
        old = self.mcp_sessions.pop(name, None)
        self.mcp_sessions[name] = new_session
        return old

    async def cancel_owned_tasks(self) -> None:
        """Cancel and await every callback owned by this session."""
        owned_tasks = {*self.run_tasks, *self.audio_tasks, *self.startup_tasks}
        if self.current_task is not None:
            owned_tasks.add(self.current_task)
        for task in owned_tasks:
            task.cancel()
        if owned_tasks:
            await asyncio.gather(*owned_tasks, return_exceptions=True)

    async def invalidate_thread(self) -> None:
        """Refuse further work after the session's thread was deleted."""
        self.thread_deleted = True
        self.thread_queues.clear()
        await self.cancel_owned_tasks()

    async def delete(self):
        """Delete the session."""
        await self.cancel_owned_tasks()

        if self.files_dir.is_dir():
            shutil.rmtree(self.files_dir)
        ws_sessions_sid.pop(self.socket_id, None)
        ws_sessions_id.pop(self.id, None)

        from chainlit.approval import orphan_session_approvals

        await orphan_session_approvals(self.generation)

        from chainlit.mcp_oauth import get_pending_authorizations

        get_pending_authorizations().cancel_session(self.id)
        oauth_tasks = [
            task
            for task in self.mcp_oauth_tasks.values()
            if task is not asyncio.current_task()
        ]
        self.mcp_oauth_tasks.clear()
        for task in oauth_tasks:
            task.cancel()
        if oauth_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*oauth_tasks, return_exceptions=True),
                    timeout=_CLOSE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "MCP OAuth tasks did not stop within %.1fs — cancelling",
                    _CLOSE_TIMEOUT,
                )

        for mcp_session in list(self.mcp_sessions.values()):
            try:
                await mcp_session.close()
            except Exception:
                logger.debug(
                    "Error closing MCP session %r during session delete",
                    mcp_session.name,
                    exc_info=True,
                )
        self.mcp_sessions.clear()
        self.mcp_reservations.clear()

    async def flush_method_queue(self):
        for method_name, queue in self.thread_queues.items():
            while queue:
                method, self, args, kwargs = queue.popleft()
                try:
                    await method(self, *args, **kwargs)
                except Exception as e:
                    logger.error(f"Error while flushing {method_name}: {e}")

    @classmethod
    def get(cls, socket_id: str):
        """Get session by socket id."""
        return ws_sessions_sid.get(socket_id)

    @classmethod
    def get_by_id(cls, session_id: str):
        """Get session by session id."""
        return ws_sessions_id.get(session_id)

    @classmethod
    def sessions_for_user(cls, user_identifier: str) -> List["WebsocketSession"]:
        """Return the live sessions authenticated as this user.

        One user can hold several sessions (multiple tabs, devices, or hosts).
        Thread-level UI state belongs to the user, so emitters fan it out to
        every session in this list.
        """
        return [
            session
            for session in ws_sessions_id.values()
            if session.user is not None and session.user.identifier == user_identifier
        ]

    @classmethod
    def sessions_for_thread(cls, thread_id: str) -> List["WebsocketSession"]:
        return [
            session
            for session in ws_sessions_id.values()
            if session.thread_id == thread_id
        ]

    @classmethod
    def require(cls, socket_id: str):
        """Throws an exception if the session is not found."""
        if session := cls.get(socket_id):
            return session
        raise ValueError("Session not found")


ws_sessions_sid: Dict[str, WebsocketSession] = {}
ws_sessions_id: Dict[str, WebsocketSession] = {}
