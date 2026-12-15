"""Пошаговый логин: setup → code → verify. Неинтерактивно, для агента."""

import argparse
import asyncio
import getpass
import sys

from telethon import TelegramClient
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    FloodWaitError,
)

from . import config


def cmd_setup(args):
    api_id = args.api_id or input("api_id: ").strip()
    api_hash = args.api_hash or input("api_hash: ").strip()
    phone = args.phone or input("phone (+...): ").strip()
    password = args.password
    if password is None:
        password = getpass.getpass("2FA password (empty if none): ")
    cfg = config.init_config(int(api_id), api_hash, phone, password)
    print(f"config saved: {config.CONFIG_PATH} (port {cfg['port']})")


async def _send_code():
    cfg = config.load_config()
    client = TelegramClient(str(config.SESSION_PATH), cfg["api_id"], cfg["api_hash"])
    await client.connect()
    try:
        sent = await client.send_code_request(cfg["phone"])
        cfg["phone_code_hash"] = sent.phone_code_hash
        config.save_config(cfg)
        print(
            f"code sent via {sent.type.__class__.__name__}, next_type={getattr(sent, 'next_type', None)}"
        )
    finally:
        await client.disconnect()


async def _verify(code: str):
    cfg = config.load_config()
    client = TelegramClient(str(config.SESSION_PATH), cfg["api_id"], cfg["api_hash"])
    await client.connect()
    try:
        try:
            await client.sign_in(
                cfg["phone"], code=code, phone_code_hash=cfg.get("phone_code_hash")
            )
        except SessionPasswordNeededError:
            print("2FA required, using stored password...")
            await client.sign_in(password=cfg.get("password", ""))
        me = await client.get_me()
        from telethon import utils

        print(f"OK: authorized as {utils.get_display_name(me)} (id={me.id})")
    except PhoneCodeInvalidError:
        print("ERROR: invalid code", file=sys.stderr)
        sys.exit(3)
    except FloodWaitError as e:
        print(f"ERROR: flood wait {e.seconds}s", file=sys.stderr)
        sys.exit(4)
    finally:
        await client.disconnect()


def main():
    p = argparse.ArgumentParser(prog="python -m tg_agent.login")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("setup")
    sp.add_argument("--api-id", type=int)
    sp.add_argument("--api-hash")
    sp.add_argument("--phone")
    sp.add_argument("--password")
    sp.set_defaults(func=cmd_setup)

    sub.add_parser("code").set_defaults(func=lambda a: asyncio.run(_send_code()))

    sp = sub.add_parser("verify")
    sp.add_argument("code")
    sp.set_defaults(func=lambda a: asyncio.run(_verify(a.code)))

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
