import mimetypes
import re
import uuid
from datetime import datetime
from io import BytesIO
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Union

if TYPE_CHECKING:
    from discord.abc import MessageableChannel

import discord
import filetype
import httpx
from discord.ui import Button, View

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

FEEDBACK_VIEW_TIMEOUT = 900


class FeedbackView(View):
    def __init__(self, step_id: str):
        # Bounded so a view cannot be clicked (or replayed) forever; the
        # view also stops after the first click (see _record_feedback).
        super().__init__(timeout=FEEDBACK_VIEW_TIMEOUT)
        self.step_id = step_id
        self._handled = False

    async def _record_feedback(self, interaction, value, reaction: str):
        if self._handled:
            return
        self._handled = True
        for child in self.children:
            if isinstance(child, Button):
                child.disabled = True
        self.stop()
        if data_layer := get_data_layer():
            try:
                feedback = Feedback(forId=self.step_id, value=value)
                await data_layer.upsert_feedback(feedback)
            except Exception as e:
                logger.error(f"Error upserting feedback: {e}")
        if interaction.message:
            await interaction.message.edit(view=self)
            await interaction.message.add_reaction(reaction)

    @discord.ui.button(label="👎")
    async def thumbs_down(self, interaction: discord.Interaction, button: Button):
        await self._record_feedback(interaction, 0, "👎")

    @discord.ui.button(label="👍")
    async def thumbs_up(self, interaction: discord.Interaction, button: Button):
        await self._record_feedback(interaction, 1, "👍")


class DiscordEmitter(BaseChainlitEmitter):
    def __init__(self, session: HTTPSession, channel: "MessageableChannel"):
        super().__init__(session)
        self.channel = channel

    async def send_element(self, element_dict: ElementDict):
        if element_dict.get("display") != "inline":
            return

        persisted_file = self.session.files.get(element_dict.get("chainlitKey") or "")
        file: Optional[Union[BytesIO, str]] = None
        mime: Optional[str] = None

        if persisted_file:
            file = str(persisted_file["path"])
            mime = element_dict.get("mime")
        elif file_url := element_dict.get("url"):
            async with httpx.AsyncClient() as client:
                response = await client.get(file_url)
                if response.status_code == 200:
                    file = BytesIO(response.content)
                    mime = filetype.guess_mime(file)

        if not file:
            return

        element_name: str = element_dict.get("name", "Untitled")

        if mime:
            file_extension = mimetypes.guess_extension(mime)
            if file_extension:
                element_name += file_extension

        file_obj = discord.File(file, filename=element_name)
        await self.channel.send(file=file_obj)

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
            enable_feedback = get_data_layer()
            message = await self.channel.send(step_dict["output"])

            if enable_feedback:
                current_run = context.current_run
                scorable_id = current_run.id if current_run else step_dict.get("id")
                if not scorable_id:
                    return
                view = FeedbackView(scorable_id)
                await message.edit(view=view)

    async def update_step(self, step_dict: StepDict):
        if not step_dict["type"] == "assistant_message":
            return

        await self.send_step(step_dict)


intents = discord.Intents.default()
intents.message_content = True

client = discord.Client(intents=intents)


def init_discord_context(
    session: HTTPSession,
    channel: "MessageableChannel",
    message: discord.Message,
) -> ChainlitContext:
    emitter = DiscordEmitter(session=session, channel=channel)
    context = ChainlitContext(session=session, emitter=emitter)
    context_var.set(context)
    user_session.set("discord_message", message)
    user_session.set("discord_channel", channel)
    return context


users_by_discord_id: Dict[int, Union[User, PersistedUser]] = {}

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


USER_PREFIX = "discord_"


async def get_user(discord_user: Union[discord.User, discord.Member]):
    metadata = {
        "name": discord_user.name,
        "id": discord_user.id,
    }
    expected = f"discord:{discord_user.id}"
    cached = users_by_discord_id.get(discord_user.id)
    if cached is not None:
        # Binding is by immutable platform id: valid when the identifier is
        # the modern one or the cached metadata carries this id (legacy rows
        # keep their old identifier). A stale profile name is refreshed in
        # place; a mismatched id falls through to full re-resolution.
        if cached.identifier == expected or str(
            (cached.metadata or {}).get("id")
        ) == str(discord_user.id):
            if cached.metadata != metadata:
                cached.metadata = metadata
            return _touch_cached_user(users_by_discord_id, discord_user.id, cached)

    user = User(identifier=expected, metadata=metadata)
    resolved: Union[User, PersistedUser] = _store_cached_user(
        users_by_discord_id, discord_user.id, user
    )

    if data_layer := get_data_layer():
        try:
            legacy = await data_layer.get_user(f"{USER_PREFIX}{discord_user.name}")
            if legacy and str(legacy.metadata.get("id")) == str(discord_user.id):
                legacy.metadata = metadata
                persisted_user = await data_layer.create_user(legacy)
            else:
                persisted_user = await data_layer.create_user(user)
            if persisted_user:
                resolved = _store_cached_user(
                    users_by_discord_id, discord_user.id, persisted_user
                )
        except Exception as e:
            logger.error(f"Error creating user: {e}")

    return resolved


async def download_discord_files(
    session: HTTPSession, attachments: List[discord.Attachment]
):
    files = [
        PlatformAttachment(
            url=attachment.url,
            name=attachment.filename,
            mime=attachment.content_type or "application/octet-stream",
        )
        for attachment in attachments
    ]
    return await download_platform_files(session, files)


def clean_content(message: discord.Message):
    if not client.user:
        return message.content

    # Regex to find mentions of the bot
    bot_mention = f"<@!?{client.user.id}>"
    # Replace the bot's mention with nothing
    return re.sub(bot_mention, "", message.content).strip()


async def process_discord_message(
    message: discord.Message,
    thread_id: str,
    thread_name: str,
    channel: "MessageableChannel",
    bind_thread_to_user=False,
):
    await guard_pending_approval(thread_id)
    async with queued_thread_execution(thread_id):
        await _process_discord_message_locked(
            message, thread_id, thread_name, channel, bind_thread_to_user
        )


async def _process_discord_message_locked(
    message: discord.Message,
    thread_id: str,
    thread_name: str,
    channel: "MessageableChannel",
    bind_thread_to_user=False,
):
    user = await get_user(message.author)

    text = clean_content(message)
    discord_files = message.attachments

    session_id = str(uuid.uuid4())
    session = HTTPSession(
        id=session_id,
        thread_id=thread_id,
        user=user,
        client_type="discord",
    )

    ctx = init_discord_context(
        session=session,
        channel=channel,
        message=message,
    )

    file_elements = await download_discord_files(session, discord_files)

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
        async with channel.typing():
            await on_message(msg)

    if on_chat_end := config.code.on_chat_end:
        await on_chat_end()

    if data_layer := get_data_layer():
        user_id = None
        if isinstance(user, PersistedUser):
            user_id = user.id if bind_thread_to_user else None

        try:
            await data_layer.update_thread(
                thread_id=thread_id,
                name=thread_name,
                metadata=ctx.session.to_persistable(),
                user_id=user_id,
            )
        except Exception as e:
            logger.error(f"Error updating thread: {e}")

    await ctx.session.delete()


@client.event
async def on_ready():
    logger.info(f"Logged in as {client.user}")


@client.event
async def on_message(message: discord.Message):
    if not client.user or message.author == client.user:
        return

    is_dm = isinstance(message.channel, discord.DMChannel)
    if not client.user.mentioned_in(message) and not is_dm:
        return

    thread_name: str = ""
    thread_id: str = ""
    bind_thread_to_user = False
    channel = message.channel

    if isinstance(message.channel, discord.Thread):
        thread_name = f"{message.channel.name}"
        thread_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, str(channel.id)))
    elif isinstance(message.channel, discord.ForumChannel):
        thread_name = f"{message.channel.name}"
        thread_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, str(channel.id)))
    elif isinstance(message.channel, discord.DMChannel):
        thread_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_DNS,
                str(channel.id) + datetime.today().strftime("%Y-%m-%d"),
            )
        )
        thread_name = (
            f"{message.author} Discord DM {datetime.today().strftime('%Y-%m-%d')}"
        )
        bind_thread_to_user = True
    elif isinstance(message.channel, discord.GroupChannel):
        thread_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_DNS,
                str(channel.id) + datetime.today().strftime("%Y-%m-%d"),
            )
        )
        thread_name = f"{message.channel.name}"
    elif isinstance(message.channel, discord.TextChannel):
        # Discord limits thread names to 100 characters and does not create
        # threads from empty messages.
        thread_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_DNS,
                str(channel.id) + datetime.today().strftime("%Y-%m-%d"),
            )
        )
        discord_thread_name = clean_content(message)[:100] or "Untitled"
        channel = await message.channel.create_thread(
            name=discord_thread_name, message=message
        )
        thread_name = f"{channel.name}"
    else:
        logger.warning(f"Unsupported channel type: {message.channel.type}")
        return

    await process_discord_message(
        message=message,
        thread_id=thread_id,
        thread_name=thread_name,
        channel=channel,
        bind_thread_to_user=bind_thread_to_user,
    )
