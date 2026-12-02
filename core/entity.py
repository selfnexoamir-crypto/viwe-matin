"""resolve کردن گروه هدف: یوزرنیم (@name)، آیدی عددی (-100...) یا لینک دعوت خصوصی (invite:HASH)."""
import asyncio


async def resolve_group_entity(client, ref, timeout: float = 15):
    """ref می‌تونه یوزرنیم (str)، آیدی عددی (int) یا لینک دعوت خصوصی (str با پیشوند «invite:») باشه.

    یوزرنیم مستقیم از سرور تلگرام resolve میشه و به کش/عضویت نیاز نداره.
    آیدی عددی با StringSession کش نداره، پس اگه ValueError داد get_dialogs() کش رو پر می‌کنه.
    لینک دعوت خصوصی از طریق CheckChatInviteRequest/ImportChatInviteRequest resolve میشه."""
    if isinstance(ref, str) and ref.startswith("invite:"):
        return await _resolve_invite(client, ref.split(":", 1)[1], timeout)

    if isinstance(ref, str):
        try:
            return await asyncio.wait_for(client.get_entity(ref), timeout=timeout)
        except ValueError:
            raise ValueError(f"یوزرنیم «{ref}» پیدا نشد (گروه عمومی نیست یا اشتباه نوشته شده)")

    try:
        return await asyncio.wait_for(client.get_entity(ref), timeout=timeout)
    except ValueError:
        pass
    for lim in (100, 500, None):
        await asyncio.wait_for(client.get_dialogs(limit=lim), timeout=90)
        try:
            return await asyncio.wait_for(client.get_entity(ref), timeout=timeout)
        except ValueError:
            continue
    raise ValueError(f"اکانت عضو گروه {ref} نیست یا گروه پیدا نشد")


async def _resolve_invite(client, invite_hash: str, timeout: float = 15):
    """گروه رو از روی هش لینک دعوت خصوصی پیدا می‌کنه. اگه اکانت عضو نباشه، عضو می‌شه."""
    from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
    from telethon.tl.types import ChatInviteAlready, ChatInvitePeek

    try:
        res = await asyncio.wait_for(client(CheckChatInviteRequest(invite_hash)), timeout=timeout)
    except Exception as e:
        raise ValueError(f"لینک دعوت نامعتبره یا منقضی شده: {str(e)[:150]}")

    if isinstance(res, (ChatInviteAlready, ChatInvitePeek)):
        chat = getattr(res, "chat", None)
        if chat is not None:
            return chat

    # اکانت عضو نیست → از طریق لینک دعوت عضو میشه و entity واقعی برمی‌گرده
    try:
        upd = await asyncio.wait_for(client(ImportChatInviteRequest(invite_hash)), timeout=timeout)
    except Exception as e:
        msg_ = str(e).lower()
        if "already" in msg_ or "participant" in msg_:
            # عضو هست ولی CheckChatInviteRequest این حالت رو تشخیص نداد → از دیالوگ‌ها پیدا کن
            await asyncio.wait_for(client.get_dialogs(limit=200), timeout=90)
            raise ValueError("اکانت از قبل عضوه؛ گروه رو از لیست دیالوگ‌ها پیدا کن")
        raise ValueError(f"عضویت از طریق لینک دعوت ناموفق بود: {str(e)[:150]}")

    chats = getattr(upd, "chats", None)
    if chats:
        return chats[0]
    raise ValueError("گروه از طریق لینک دعوت پیدا نشد")
