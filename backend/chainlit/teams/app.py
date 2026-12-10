import base64
import mimetypes
import os
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, Union

if TYPE_CHECKING:
    from botbuilder.core import TurnContext
    from botbuilder.schema import Activity

from botbuilder.core import (
    BotFrameworkAdapter,
    BotFrameworkAdapterSettings,
    MessageFactory,
    TurnContext,
)
from botbuilder.schema import (
    ActionTypes,
    Activity,
    ActivityTypes,
    Attachment,
    CardAction,
    ChannelAccount,
    HeroCard,
)

from chainlit.approval import guard_pending_approval
from chainlit.config import config
from chainlit.context import ChainlitContext, HTTPSession, context, context_var
from chainlit.data import get_data_layer
from chainlit.element import ElementDict
from chainlit.emitter import BaseChainlitEmitter
from chainlit.logger import logger
from chainlit.message import Message, StepDict
from chainlit.platform_files import PlatformAttachment, download_platform_files
from chainlit.thread_execution import queued_thread_execution
from chainlit.types import Feedback
from chainlit.user import PersistedUser, User
from chainlit.user_session import user_session


class TeamsEmitter(BaseChainlitEmitter):
    def __init__(self, session: HTTPSession, turn_context: TurnContext):
        super().__init__(session)
        self.turn_context = turn_context

    async def send_element(self, element_dict: ElementDict):
        if element_dict.get("display") != "inline":
            return

        persisted_file = self.session.files.get(element_dict.get("chainlitKey") or "")
        attachment: Optional[Attachment] = None
        mime: Optional[str] = element_dict.get("mime")

        element_name: str = element_dict.get("name", "Untitled")

        if mime:
            file_extension = mimetypes.guess_extension(mime)
            if file_extension:
                element_name += file_extension

        if persisted_file:
            with open(persisted_file["path"], "rb") as file:
                dencoded_string = base64.b64encode(file.read()).decode()
                content_url = f"data:{mime};base64,{dencoded_string}"
                attachment = Attachment(
                    content_type=mime, content_url=content_url, name=element_name
                )

        elif url := element_dict.get("url"):
            attachment = Attachment(
                content_type=mime, content_url=url, name=element_name
            )

        if not attachment:
            return

        await self.turn_context.send_activity(Activity(attachments=[attachment]))

    async def send_step(self, step_dict: StepDict):
        if not step_dict["type"] == "assistant_message":
            return

        step_type = step_dict.get("type")
        is_message = step_type in [
            "user_message",
            "assistant_message",
        ]
        is_empty_output = not step_dict.get("output")

        if is_empty_output or not is_message:
            return
        else:
            reply = MessageFactory.text(step_dict["output"])
            enable_feedback = get_data_layer()
            if enable_feedback:
                current_run = context.current_run
                scorable_id = current_run.id if current_run else step_dict["id"]
                like_button = CardAction(
                    type=ActionTypes.message_back,
                    title="👍",
                    text="like",
                    value={"feedback": "like", "step_id": scorable_id},
                )
                dislike_button = CardAction(
                    type=ActionTypes.message_back,
                    title="👎",
                    text="dislike",
                    value={"feedback": "dislike", "step_id": scorable_id},
                )
                card = HeroCard(buttons=[like_button, dislike_button])
                attachment = Attachment(
                    content_type="application/vnd.microsoft.card.hero", content=card
                )
                reply.attachments = [attachment]

            await self.turn_context.send_activity(reply)

    async def update_step(self, step_dict: StepDict):
        if not step_dict["type"] == "assistant_message":
            return

        await self.send_step(step_dict)


adapter_settings = BotFrameworkAdapterSettings(
    app_id=os.environ.get("TEAMS_APP_ID"),
    app_password=os.environ.get("TEAMS_APP_PASSWORD"),
    channel_auth_tenant=os.environ.get("TEAMS_APP_TENANT_ID"),
)
adapter = BotFrameworkAdapter(adapter_settings)


def init_teams_context(
    session: HTTPSession,
    turn_context: TurnContext,
) -> ChainlitContext:
    emitter = TeamsEmitter(session=session, turn_context=turn_context)
    context = ChainlitContext(session=session, emitter=emitter)
    context_var.set(context)
    user_session.set("teams_turn_context", turn_context)
    return context


users_by_teams_id: Dict[str, Union[User, PersistedUser]] = {}

MAX_IDENTITY_CACHE_SIZE = 1024


def _store_cached_user(cache: Dict[Any, Any], key: Any, user: Any) -> Any:
    cache.pop(key, None)
    cache[key] = user
    limit = MAX_IDENTITY_CACHE_SIZE if MAX_IDENTITY_CACHE_SIZE > 0 else 1
    while len(cache) > limit:
        cache.pop(next(iter(cache)))
    return user


def _touch_cached_user(cache: Dict[Any, Any], key: Any, user: Any) -> Any:
    cache.pop(key, None)
    cache[key] = user
    return user


USER_PREFIX = "teams_"


async def get_user(teams_user: ChannelAccount):
    metadata = {
        "name": teams_user.name,
        "id": teams_user.id,
    }
    tenant_id = os.environ.get("TEAMS_APP_TENANT_ID")
    subject = f"{tenant_id}:{teams_user.id}" if tenant_id else str(teams_user.id)
    expected = f"teams:{subject}"
    cached = users_by_teams_id.get(teams_user.id)
    if cached is not None:
        metadata_id_matches = str((cached.metadata or {}).get("id")) == str(
            teams_user.id
        )
        is_modern = cached.identifier.startswith("teams:")
        if cached.identifier == expected or (metadata_id_matches and not is_modern):
            if cached.metadata != metadata:
                cached.metadata = metadata
            return _touch_cached_user(users_by_teams_id, teams_user.id, cached)

    user = User(identifier=expected, metadata=metadata)
    resolved: Union[User, PersistedUser] = _store_cached_user(
        users_by_teams_id, teams_user.id, user
    )

    if data_layer := get_data_layer():
        try:
            legacy = await data_layer.get_user(f"{USER_PREFIX}{teams_user.name}")
            if legacy and str(legacy.metadata.get("id")) == str(teams_user.id):
                legacy.metadata = metadata
                persisted_user = await data_layer.create_user(legacy)
            else:
                persisted_user = await data_layer.create_user(user)
            if persisted_user:
                resolved = _store_cached_user(
                    users_by_teams_id, teams_user.id, persisted_user
                )
        except Exception as e:
            logger.error(f"Error creating user: {e}")

    return resolved


async def download_teams_files(
    session: HTTPSession, attachments: Optional[List[Attachment]] = None
):
    files = []
    for attachment in attachments or []:
        if not isinstance(attachment.content, dict):
            continue
        content = attachment.content
        files.append(
            PlatformAttachment(
                url=content.get("downloadUrl") or "",
                name=attachment.name or "attachment",
                mime=content.get("contentType") or "application/octet-stream",
                detect_mime=True,
            )
        )
    return await download_platform_files(session, files)


def clean_content(activity: Activity):
    return activity.text.strip()


def _teams_thread_id(conversation_id: Any, day_offset: int = 0) -> str:
    today = datetime.today()
    day = today + timedelta(days=day_offset) if day_offset else today
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_DNS,
            str(conversation_id) + day.strftime("%Y-%m-%d"),
        )
    )


async def _validated_feedback_thread_id(
    data_layer: Any, conversation_id: Any, step_id: Any
) -> Optional[str]:
    """Return the thread id feedback may bind to, or None to reject.

    The step must belong to a thread derived from this conversation
    (today or yesterday, for a click just after midnight). Layers with
    ``get_step`` are checked directly; others fall back to loading the
    candidate threads. Layers with neither can only be bound, not
    validated, so the computed thread id is returned.
    """
    if not step_id or conversation_id is None:
        return None
    candidates = [
        _teams_thread_id(conversation_id),
        _teams_thread_id(conversation_id, -1),
    ]
    get_step = getattr(data_layer, "get_step", None)
    if callable(get_step):
        try:
            step = await get_step(step_id)
        except Exception as e:
            logger.error(f"Error validating Teams feedback step: {e}")
            return None
        if step is None:
            return None
        step_thread = (
            step.get("threadId")
            if isinstance(step, dict)
            else getattr(step, "threadId", None)
        )
        return step_thread if step_thread in candidates else None
    get_thread = getattr(data_layer, "get_thread", None)
    if not callable(get_thread):
        return candidates[0]
    for candidate in candidates:
        try:
            thread = await get_thread(candidate)
        except Exception as e:
            logger.error(f"Error validating Teams feedback thread: {e}")
            return None
        steps = thread.get("steps") if isinstance(thread, dict) else None
        if isinstance(steps, list) and any(
            isinstance(s, dict) and s.get("id") == step_id for s in steps
        ):
            return candidate
    return None


async def process_teams_message(
    turn_context: TurnContext,
    thread_name: str,
):
    thread_id = _teams_thread_id(turn_context.activity.conversation.id)
    await guard_pending_approval(thread_id)
    async with queued_thread_execution(thread_id):
        await _process_teams_message_locked(turn_context, thread_id, thread_name)


async def _process_teams_message_locked(
    turn_context: TurnContext,
    thread_id: str,
    thread_name: str,
):
    user = await get_user(turn_context.activity.from_property)

    text = clean_content(turn_context.activity)
    teams_files = turn_context.activity.attachments

    session_id = str(uuid.uuid4())

    session = HTTPSession(
        id=session_id,
        thread_id=thread_id,
        user=user,
        client_type="teams",
    )

    ctx = init_teams_context(
        session=session,
        turn_context=turn_context,
    )

    file_elements = await download_teams_files(session, teams_files)

    if on_chat_start := config.code.on_chat_start:
        await on_chat_start()

    msg = Message(
        content=text,
        elements=file_elements,
        type="user_message",
        author=user.metadata.get("name"),
    )

    await msg.send()

    if on_message := config.code.on_message:
        await on_message(msg)

    if on_chat_end := config.code.on_chat_end:
        await on_chat_end()

    if data_layer := get_data_layer():
        if isinstance(user, PersistedUser):
            conversation_type = str(
                getattr(turn_context.activity.conversation, "conversation_type", "")
            ).lower()
            try:
                await data_layer.update_thread(
                    thread_id=thread_id,
                    name=thread_name,
                    metadata=ctx.session.to_persistable(),
                    user_id=user.id if conversation_type == "personal" else None,
                )
            except Exception as e:
                logger.error(f"Error updating thread: {e}")

    await ctx.session.delete()


async def handle_message(turn_context: TurnContext):
    if turn_context.activity.type == ActivityTypes.message:
        if (
            turn_context.activity.text == "like"
            or turn_context.activity.text == "dislike"
        ):
            feedback_value: Literal[0, 1] = (
                0 if turn_context.activity.text == "dislike" else 1
            )
            value = turn_context.activity.value
            step_id = value.get("step_id") if isinstance(value, dict) else None
            if data_layer := get_data_layer():
                if not step_id:
                    logger.warning("Rejecting Teams feedback without a step_id")
                    return
                conversation = getattr(turn_context.activity, "conversation", None)
                validated_thread_id = await _validated_feedback_thread_id(
                    data_layer,
                    getattr(conversation, "id", None),
                    step_id,
                )
                if validated_thread_id is None:
                    logger.warning(
                        "Rejecting Teams feedback for step %s outside this conversation",
                        step_id,
                    )
                    return
                await data_layer.upsert_feedback(
                    Feedback(
                        forId=step_id,
                        value=feedback_value,
                        threadId=validated_thread_id,
                    )
                )
            updated_text = "👍" if turn_context.activity.text == "like" else "👎"
            # Update the existing message to remove the buttons
            updated_message = Activity(
                type=ActivityTypes.message,
                id=turn_context.activity.reply_to_id,
                text=updated_text,
                attachments=[],
            )
            await turn_context.update_activity(updated_message)
        else:
            # Send typing activity
            typing_activity = Activity(
                type=ActivityTypes.typing,
                from_property=turn_context.activity.recipient,
                recipient=turn_context.activity.from_property,
                conversation=turn_context.activity.conversation,
            )
            await turn_context.send_activity(typing_activity)
            thread_name = f"{turn_context.activity.from_property.name} Teams DM {datetime.today().strftime('%Y-%m-%d')}"
            await process_teams_message(turn_context, thread_name)


async def on_turn(turn_context: TurnContext):
    await handle_message(turn_context)


# Create the main bot class
class TeamsBot:
    async def on_turn(self, turn_context: TurnContext):
        await on_turn(turn_context)


# Create the bot instance
bot = TeamsBot()
