#!/usr/bin/env python3
"""Test de régression TL avec le VRAI telethon (run_live_test.py stubbe
telethon, donc la sérialisation y est impossible).

Vérifie que set_bot_commands() construit une SetBotCommandsRequest qui se
sérialise (bytes()) et porte le bon scope (chat privé du owner).

Usage : .venv/bin/python tests/test_set_commands_tl.py
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="tg_recap_tltest_"))
os.environ.setdefault("RECAP_DATA_DIR", str(TMP))
os.environ.setdefault("TG_API_ID", "123456")
os.environ.setdefault("TG_API_HASH", "x" * 32)
os.environ.setdefault("TG_BOT_TOKEN", "123:abc")
os.environ.setdefault("MISTRAL_API_KEY", "test-key")
os.environ.setdefault("MY_USER_ID", "1209485220")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telethon.tl import functions as tl_functions  # vrai telethon
import recap


class FakeBot:
    def __init__(self):
        self.requests = []

    async def __call__(self, req):
        self.requests.append(req)
        return True


async def main():
    cfg = recap.Config()
    bot = FakeBot()
    await recap.set_bot_commands(bot, cfg)
    assert len(bot.requests) == 1, "une seule requête attendue"
    req = bot.requests[0]
    assert isinstance(req, tl_functions.bots.SetBotCommandsRequest)
    data = bytes(req)  # lève "a TLObject was expected..." si un champ est invalide
    assert len(data) > 0
    scope_name = type(req.scope).__name__
    assert "Users" in scope_name or "AllPrivateChats" in scope_name, scope_name
    assert len(req.commands) == len(recap.BOT_COMMANDS)
    print(f"OK : SetBotCommandsRequest sérialise ({len(data)} octets), "
          f"scope={scope_name}, {len(req.commands)} commandes")


if __name__ == "__main__":
    asyncio.run(main())
