"""Import only from the already admitted WeCom/API service, never a second writer."""
import asyncio
import json
import os, socket, struct, pwd

def require(value):
    if not value:
        raise RuntimeError("maintenance handoff not confirmed")



async def submit(e):
    from core.release_gate import require_permit, pool_lease
    from core.database import get_db
    from core.org_scoped_db import OrgScopedDB
    from schemas.wecom import WecomIncomingMessage
    from services.wecom.wecom_message_service import WecomMessageService
    from services.wecom.command_handler import _COMMAND_PATTERNS
    from services.wecom.actor_enqueue import enqueue_wecom_message,_stable_ids
    from services.handlers import get_handler
    from schemas.message import GenerationType
    lease=pool_lease()
    require(lease is not None and lease.role in ("api","wecom") and lease.active)
    require_permit()
    require(e["kind"]=="wecom")
    org=None if e["org"]=="personal" else e["org"]
    body=e["message"]
    text=body["text"].strip()
    # Commands are not generation requests and must not be replayed as chat.
    require(text and (len(text)>10 or not any(rx.match(text) for rx,_ in _COMMAND_PATTERNS)))
    sender=body["sender"]
    msg=WecomIncomingMessage(msgid=e["msgid"],wecom_userid=sender,corp_id=e["corp"],
        chatid=sender,chattype="single",msgtype="text",channel={"ws":"smart_robot","http":"app"}[body["channel"]],
        org_id=org,text_content=body["text"])
    user=e["user"]
    ids=_stable_ids(msg,user)
    db=OrgScopedDB(get_db(),org)
    svc=WecomMessageService(db)
    mapping=await svc._user_svc._find_mapping(sender,e["corp"],org_id=org)
    require(mapping and str(mapping["user_id"])==user and svc._get_user_balance(user)>0)
    conversation=await svc._get_or_create_conversation(user,sender,"single",e["corp"],org)
    handler=get_handler(GenerationType.CHAT,db,org_id=org,user_id=user,request_id="wecom_"+e["msgid"])
    require_permit()
    result=await enqueue_wecom_message(handler=handler,msg=msg,user_id=user,
                                      conversation_id=conversation,image_urls=[])
    require((result.task_id,result.input_message_id,result.output_message_id)==(ids["task"],ids["input"],ids["output"]))


async def drain():
    if os.environ.get("EA_WECHAT_HANDOFF")!="1":
        return
    from core.release_gate import require_permit, pool_lease
    lease=pool_lease()
    require(lease and lease.active and lease.role=="wecom")
    while True:
        require_permit()
        reader, writer=await asyncio.wait_for(asyncio.open_unix_connection(
            "/run/everydayai-intake/transfer.sock",limit=1100000),3)
        try:
            sock=writer.get_extra_info("socket")
            pid,uid,_=struct.unpack("3i",sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            require(uid==pwd.getpwnam("ea-intake").pw_uid and pid>1)
            writer.write(b"next\n")
            await writer.drain()
            envelope=json.loads(await asyncio.wait_for(reader.readline(),6))
            if envelope=={"empty":True}:
                return
            require(set(envelope)=={"record"})
            await submit(envelope["record"])
            writer.write(b"readback\n")
            await writer.drain()
            require(await asyncio.wait_for(reader.readline(),6)==b"confirmed\n")
        finally:
            writer.close()
            await writer.wait_closed()
