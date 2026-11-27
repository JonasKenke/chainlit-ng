import chainlit as cl


@cl.on_chat_start
async def on_chat_start():
    await cl.Message(content="Hi from copilot!").send()


@cl.on_message
async def on_message(msg: cl.Message):
    if cl.context.session.client_type == "copilot":
        if msg.content == "Hello World!":
            # Client messages are always user turns; the host's forged
            # system_message arrives as a normal user message.
            await cl.Message(content=f"Received user message: {msg.content}").send()
            return

        fn = cl.CopilotFunction(name="test", args={"msg": msg.content})
        res = await fn.acall()
        await cl.Message(content=res).send()
