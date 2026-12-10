import os

from dotenv import load_dotenv

# ruff: noqa: E402
# Keep this here to ensure imports have environment available.
env_file = os.getenv("CHAINLIT_ENV_FILE", ".env")
env_found = load_dotenv(dotenv_path=os.path.join(os.getcwd(), env_file))

from chainlit.logger import logger

if env_found:
    logger.info(f"Loaded {env_file} file")

import asyncio
from typing import TYPE_CHECKING, Any, Dict

from pydantic.dataclasses import dataclass

import chainlit.input_widget as input_widget
from chainlit.action import Action
from chainlit.approval import (
    Approval,
    ApprovalAuthRequired,
    ApprovalDecision,
    ApprovalError,
    ApprovalInvalidArguments,
    ApprovalLimitReached,
    ApprovalNotFound,
    ApprovalNotPending,
    ApprovalNotReady,
    ApprovalPending,
    ApprovalPersistenceError,
    ApprovalSessionMismatch,
    ApprovalThreadMismatch,
    ApprovalUnsupported,
    QuestionAlreadyAsked,
    QuestionAuthRequired,
    QuestionError,
    QuestionInvalid,
    QuestionLimitReached,
    QuestionNotPending,
    QuestionNotReady,
    QuestionPersistenceError,
    QuestionThreadMismatch,
    QuestionUnsupported,
)
from chainlit.cache import cache
from chainlit.chat_context import chat_context
from chainlit.chat_settings import ChatSettings
from chainlit.context import context, request
from chainlit.element import (
    Audio,
    CustomElement,
    Dataframe,
    File,
    Image,
    Pdf,
    Plotly,
    Pyplot,
    Task,
    TaskList,
    TaskStatus,
    Text,
    Video,
)
from chainlit.emitter import open_side_view, refresh_threads, update_thread_title
from chainlit.message import (
    AskActionMessage,
    AskElementMessage,
    AskFileMessage,
    AskUserMessage,
    ErrorMessage,
    Message,
)
from chainlit.mode import Mode, ModeOption
from chainlit.question import (
    Question,
    QuestionAnswer,
    QuestionFieldAnswer,
    QuestionOption,
    ask,
)
from chainlit.sidebar import ElementSidebar
from chainlit.skill import (
    get_skill,
    list_skills,
    load_user_skills,
    render_skill,
    skill_tool,
    skills_catalog,
)
from chainlit.step import Step, step
from chainlit.sync import make_async, run_sync
from chainlit.types import (
    ChatProfile,
    HookInput,
    InputAudioChunk,
    OutputAudioChunk,
    ScheduledTaskResult,
    Starter,
    StarterCategory,
)
from chainlit.user import PersistedUser, User
from chainlit.user_session import user_session
from chainlit.utils import make_module_getattr
from chainlit.version import __version__

from .callbacks import (
    action_callback,
    after_scheduled_task,
    author_rename,
    data_layer,
    header_auth_callback,
    oauth_callback,
    on_app_shutdown,
    on_app_startup,
    on_audio_chunk,
    on_audio_end,
    on_audio_start,
    on_chat_end,
    on_chat_resume,
    on_chat_start,
    on_feedback,
    on_logout,
    on_mcp_connect,
    on_mcp_disconnect,
    on_message,
    on_mode_update,
    on_settings_edit,
    on_settings_update,
    on_shared_thread_view,
    on_slack_reaction_added,
    on_stop,
    on_window_message,
    password_auth_callback,
    send_window_message,
    set_chat_profiles,
    set_scheduled_task_models,
    set_shared_author_label,
    set_starter_categories,
    set_starters,
)

if TYPE_CHECKING:
    from chainlit.langchain.callbacks import (
        AsyncLangchainCallbackHandler,
        LangchainCallbackHandler,
    )
    from chainlit.llama_index.callbacks import LlamaIndexCallbackHandler
    from chainlit.semantic_kernel import SemanticKernelFilter


def sleep(duration: int):
    """
    Sleep for a given duration.
    Args:
        duration (int): The duration in seconds.
    """
    return asyncio.sleep(duration)


@dataclass()
class CopilotFunction:
    name: str
    args: Dict[str, Any]

    def acall(self):
        return context.emitter.send_call_fn(self.name, self.args)


__getattr__ = make_module_getattr(
    {
        "LangchainCallbackHandler": "chainlit.langchain.callbacks",
        "AsyncLangchainCallbackHandler": "chainlit.langchain.callbacks",
        "LlamaIndexCallbackHandler": "chainlit.llama_index.callbacks",
        "SemanticKernelFilter": "chainlit.semantic_kernel",
        "server": "chainlit.server",
    }
)

__all__ = [
    "Action",
    "Approval",
    "ApprovalAuthRequired",
    "ApprovalDecision",
    "ApprovalError",
    "ApprovalInvalidArguments",
    "ApprovalLimitReached",
    "ApprovalNotFound",
    "ApprovalNotPending",
    "ApprovalNotReady",
    "ApprovalPending",
    "ApprovalPersistenceError",
    "ApprovalSessionMismatch",
    "ApprovalThreadMismatch",
    "ApprovalUnsupported",
    "AskActionMessage",
    "AskElementMessage",
    "AskFileMessage",
    "AskUserMessage",
    "AsyncLangchainCallbackHandler",
    "Audio",
    "ChatProfile",
    "ChatSettings",
    "CopilotFunction",
    "CustomElement",
    "Dataframe",
    "ElementSidebar",
    "ErrorMessage",
    "File",
    "HookInput",
    "Image",
    "InputAudioChunk",
    "LangchainCallbackHandler",
    "LlamaIndexCallbackHandler",
    "Message",
    "Mode",
    "ModeOption",
    "OutputAudioChunk",
    "Pdf",
    "PersistedUser",
    "Plotly",
    "Pyplot",
    "Question",
    "QuestionAlreadyAsked",
    "QuestionAnswer",
    "QuestionAuthRequired",
    "QuestionError",
    "QuestionFieldAnswer",
    "QuestionInvalid",
    "QuestionLimitReached",
    "QuestionNotPending",
    "QuestionNotReady",
    "QuestionOption",
    "QuestionPersistenceError",
    "QuestionThreadMismatch",
    "QuestionUnsupported",
    "ScheduledTaskResult",
    "SemanticKernelFilter",
    "Starter",
    "StarterCategory",
    "Step",
    "Task",
    "TaskList",
    "TaskStatus",
    "Text",
    "User",
    "Video",
    "__version__",
    "action_callback",
    "after_scheduled_task",
    "ask",
    "author_rename",
    "cache",
    "chat_context",
    "context",
    "data_layer",
    "get_skill",
    "header_auth_callback",
    "input_widget",
    "list_skills",
    "load_user_skills",
    "make_async",
    "oauth_callback",
    "on_app_shutdown",
    "on_app_startup",
    "on_audio_chunk",
    "on_audio_end",
    "on_audio_start",
    "on_chat_end",
    "on_chat_resume",
    "on_chat_start",
    "on_feedback",
    "on_logout",
    "on_mcp_connect",
    "on_mcp_disconnect",
    "on_message",
    "on_mode_update",
    "on_settings_edit",
    "on_settings_update",
    "on_shared_thread_view",
    "on_slack_reaction_added",
    "on_stop",
    "on_window_message",
    "open_side_view",
    "password_auth_callback",
    "refresh_threads",
    "render_skill",
    "request",
    "run_sync",
    "send_window_message",
    "set_chat_profiles",
    "set_scheduled_task_models",
    "set_shared_author_label",
    "set_starter_categories",
    "set_starters",
    "skill_tool",
    "skills_catalog",
    "sleep",
    "step",
    "update_thread_title",
    "user_session",
]


def __dir__():
    return __all__
