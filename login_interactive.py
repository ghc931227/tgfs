#!/usr/bin/env python
"""TGFS 用户账号交互式登录脚本 (由部署助手驱动).

用法: TGFS_API_ID=... TGFS_API_HASH=... TGFS_PROXY=... \
      python login_interactive.py <phone_with_country_code>
流程: 发送验证码请求 -> 轮询等待 /home/tgfs/.tgfs_code 文件中的验证码
     -> 登录 -> (如需两步验证, 轮询 /home/tgfs/.tgfs_pw)
     -> 保存 session 到 /home/tgfs/data/account.session

注意: API_ID / API_HASH 从环境变量读取, 不写入本文件 (防止泄露进 git 历史)。
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from telethon import TelegramClient
from telethon.sessions import StringSession

from tgfs.telegram.impl.telethon import Session, PROXY

API_ID = int(os.environ.get("TGFS_API_ID", "0"))
API_HASH = os.environ.get("TGFS_API_HASH", "")
if not API_ID or not API_HASH:
    sys.exit("ERROR: set TGFS_API_ID / TGFS_API_HASH env vars first")
PHONE = sys.argv[1]
SESSION_FILE = "/home/tgfs/data/account.session"
CODE_FILE = "/home/tgfs/.tgfs_code"
PW_FILE = "/home/tgfs/.tgfs_pw"


def wait_file(path, timeout=600):
    for _ in range(timeout):
        if os.path.exists(path):
            with open(path) as f:
                v = f.read().strip()
            os.remove(path)
            if v:
                return v
        time.sleep(1)
    return None


async def main():
    sess = Session(SESSION_FILE)
    saved = sess.get()
    client = TelegramClient(
        StringSession(saved) if saved else StringSession(),
        API_ID,
        API_HASH,
        proxy=PROXY,
    )
    await client.connect()
    if await client.is_user_authorized():
        me = await client.get_me()
        print("ALREADY_AUTHORIZED", me.id, me.username, flush=True)
        return
    await client.send_code_request(PHONE)
    print("CODE_SENT", flush=True)
    code = wait_file(CODE_FILE)
    if not code:
        print("TIMEOUT_WAITING_CODE", flush=True)
        return
    try:
        await client.sign_in(phone=PHONE, code=code)
    except Exception as e:
        if "SessionPasswordNeededError" in type(e).__name__ or "password" in repr(e).lower():
            print("PASSWORD_REQUIRED", flush=True)
            pw = wait_file(PW_FILE)
            if not pw:
                print("TIMEOUT_WAITING_PW", flush=True)
                return
            await client.sign_in(password=pw)
        else:
            print("SIGNIN_FAIL", repr(e), flush=True)
            return
    me = await client.get_me()
    sess.save(client.session.save())
    print("LOGIN_OK", me.id, me.username, flush=True)


asyncio.run(main())
