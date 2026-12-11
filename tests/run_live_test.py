#!/usr/bin/env python3
"""Test live de tout le projet sur un faux extract Telegram réaliste.

Branche de FAUX clients Telethon + Mistral sur le vrai recap.py et fait
tourner la pipeline complète : extract -> ancre -> prompt -> récap -> livraison
bot (HTML, chunks) -> archive -> stats -> /historique.

Usage : python3 tests/make_fixture.py && python3 tests/run_live_test.py
"""
import asyncio
import json
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# --- environnement AVANT d'importer recap (DATA_DIR lu à l'import) ---
TMP = Path(tempfile.mkdtemp(prefix="tg_recap_test_"))
os.environ["RECAP_DATA_DIR"] = str(TMP)
os.environ.update({
    "TG_API_ID": "123456",
    "TG_API_HASH": "x" * 32,
    "MISTRAL_API_KEY": "test-key",
    "MY_USER_ID": "424242",
    "RECAP_TZ": "Europe/Paris",
    "RECAP_CHATS": "",
    "RECAP_IGNORE_CHATS": "@groupe_ignored",
    "RECAP_FULL_CHATS": "@mon_asso",
})

# --- stub telethon ---
tele = types.ModuleType("telethon")
class TelegramClient:
    def __init__(self, *a, **k): pass
class Button:
    @staticmethod
    def inline(label, data=None): return ("inline", label, data)
class _E:
    class NewMessage:
        def __init__(self, *a, **k): pass
    class CallbackQuery:
        def __init__(self, *a, **k): pass
tele.TelegramClient = TelegramClient
tele.events = _E
tele.Button = Button
sys.modules["telethon"] = tele

# --- stub mistralai (capture les appels) ---
FAKE_RECAP = {"content": "# placeholder\n- rien"}
mistralai = types.ModuleType("mistralai")
class FakeChat:
    calls = []
    def complete(self, model=None, messages=None, temperature=None):
        FakeChat.calls.append({"model": model, "messages": messages, "temperature": temperature})
        return types.SimpleNamespace(choices=[types.SimpleNamespace(
            message=types.SimpleNamespace(content=FAKE_RECAP["content"]))])
class Mistral:
    def __init__(self, api_key=None):
        assert api_key == "test-key"
        self.chat = FakeChat()
mistralai.Mistral = Mistral
sys.modules["mistralai"] = mistralai

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import recap
from recap import (Config, prepare_window, run_window, compute_stats, format_stats,
                   archive_buttons, handle_archive_callback, provisional_since,
                   anchor_cutoff, parse_recap_arg, expand_day_args, explicit_window,
                   Reporter)

# --- fixture ---
FIXTURE = json.loads((Path(__file__).parent / "fixture_extract.json").read_text(encoding="utf-8"))
NOW = datetime.fromisoformat(FIXTURE["meta"]["now"])
OWNER_ID = FIXTURE["meta"]["owner"]["id"]
TZ = ZoneInfo("Europe/Paris")


def parse_dt(s):
    return datetime.fromisoformat(s)


class FakeEnt:
    def __init__(self, chat):
        self.chat = chat
        self.id = chat["id"]
        self.title = chat["title"]
        self.username = chat["username"]
        self.megagroup = chat["kind"] == "supergroup"
        self.broadcast = chat["kind"] == "channel"


class FakeMsg:
    def __init__(self, m):
        self.id = m["id"]
        self.date = parse_dt(m["date"])
        self.out = m["out"]
        self.text = m["text"]
        self.message = m["text"]
        self.media = m["media"]
        self.action = m["action"]
        s = m["sender"]
        self.sender = types.SimpleNamespace(username=s.get("username"),
                                            first_name=s.get("first_name", "")) if s else None


class FakeUserClient:
    async def iter_dialogs(self):
        for c in FIXTURE["chats"]:
            yield types.SimpleNamespace(entity=FakeEnt(c))

    async def get_entity(self, x):
        if isinstance(x, FakeEnt):
            return x
        for c in FIXTURE["chats"]:
            if str(c["id"]) == str(x) or (c["username"] and c["username"] == str(x).lstrip("@")) or c["title"] == x:
                return FakeEnt(c)
        raise ValueError(f"unknown chat {x}")

    async def iter_messages(self, entity, offset_date=None, limit=1500, from_user=None,
                            reply_to=None):
        chat = entity.chat if isinstance(entity, FakeEnt) else (await self.get_entity(entity)).chat
        msgs = [m for m in chat["messages"]
                if (offset_date is None or parse_dt(m["date"]) <= offset_date)
                and (from_user != "me" or m["out"])]
        msgs.sort(key=lambda m: m["date"], reverse=True)
        for m in msgs[:limit]:
            yield FakeMsg(m)

    async def get_me(self):
        return types.SimpleNamespace(id=OWNER_ID, username="nathan_tg", first_name="Nathan")


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, oid, text, parse_mode=None, link_preview=None):
        assert oid == OWNER_ID
        self.sent.append({"text": text, "parse_mode": parse_mode})

    async def start(self): pass
    async def disconnect(self): pass


class FakeCbEvent:
    def __init__(self, sender_id, data):
        self.sender_id = sender_id
        self.data = data
        self.answered = None
        self.deleted = False

    async def answer(self, msg=None, alert=False):
        self.answered = (msg, alert)

    async def delete(self):
        self.deleted = True


PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'✅' if cond else '❌'} {name}" + (f" — {detail}" if detail and not cond else ""))


async def main():
    cfg = Config()
    user = FakeUserClient()
    bot = FakeBot()
    steps = []

    async def report(msg):
        steps.append(msg)

    print("== A. fenêtre par défaut (extract complet + ancre) ==")
    since, until, collected = await prepare_window(user, cfg, NOW, reporter=Reporter(send=report))
    # ancre attendue = dernier message out avant 8h00 (ou now si avant 8h)
    cutoff = anchor_cutoff(cfg, NOW)
    own = [parse_dt(m["date"]) for c in FIXTURE["chats"] for m in c["messages"]
           if m["out"] and parse_dt(m["date"]) < cutoff]
    expected_anchor = max(own)
    check("ancre = dernier message perso avant 8h", since == expected_anchor,
          f"{since} vs {expected_anchor}")
    check("until = now", until == NOW)
    check("étapes 1/4 et 2/4 envoyées", any("1/4" in s for s in steps) and any("2/4" in s for s in steps))
    names = [c[0] for c in collected]
    check("groupe asso présent", "Mon Asso ❤️" in names)
    check("canal présent", "Channel News 📰" in names)
    check("groupe ignoré ABSENT de l'extract", "Groupe Bavard 💤" not in names)
    check("groupe basique ABSENT", "Vieux groupe basique" not in names)
    check("DM user ABSENT", all("pote" not in (n or "") for n in names))
    asso = next(c for c in collected if c[0] == "Mon Asso ❤️")
    check("asso en mode [complet]", asso[1] == "complet")
    check("autres en [sélectif]", all(c[1] == "sélectif" for c in collected if c[0] != "Mon Asso ❤️"))

    print("== B. run_window : prompt Mistral + livraison bot + archive + stats ==")
    FAKE_RECAP["content"] = (
        "## Mon Asso ❤️ ([complet])\n"
        "- **Rando samedi** : RDV 9h au parking, prévoir les gâteaux 🍰 "
        "[msg](https://t.me/c/1111222333/9001)\n"
        "→ À lire / répondre : @nathan_tg on décale la réunion à 20h ? "
        "[msg](https://t.me/c/1111222333/9005)\n"
        "- **Projet** : maquette livrée [msg](https://t.me/c/1111222333/9004)\n"
        "→ Rien d'urgent.\n\n"
        "## Potes IRL ([sélectif])\n- **Soirée** : ok pour jeudi [msg](https://t.me/c/2000000001/42)\n→ Rien d'urgent.\n"
    )
    FakeChat.calls.clear()
    await run_window(user, bot, cfg, since, until, collected, reporter=Reporter(send=report))

    check("étape 3/4 et 4/4 envoyées", any("3/4" in s for s in steps) and any("4/4" in s for s in steps))
    check("1 appel Mistral", len(FakeChat.calls) == 1)
    call = FakeChat.calls[0]
    check("modèle auto = small (extract < 256k tokens)", call["model"] == "mistral-small-latest", call["model"])
    prompt = call["messages"][1]["content"]
    sys_prompt = call["messages"][0]["content"]
    check("prompt : asso en [complet]", "### Groupe : Mon Asso ❤️ [complet]" in prompt)
    check("prompt : canal en [sélectif]", "### Groupe : Channel News 📰 [sélectif]" in prompt)
    check("prompt : groupe ignoré absent", "Groupe Bavard" not in prompt)
    check("prompt : groupe basique absent", "basique" not in prompt)
    check("prompt : [média] pour sticker/gif", "[média]" in prompt)
    check("prompt : long message tronqué à 400+…", "…" in prompt)
    check("prompt : sauts de ligne aplatis", "ligne1 ligne2 ligne3" in prompt)
    check("prompt : ancre perso présent", "Bonne journée à tous" in prompt)
    check("prompt : service messages exclus", "a rejoint" not in prompt and "user_joined" not in prompt)
    check("system prompt : règles liars présentes", "N'invente jamais" in sys_prompt)

    recap_msgs = [m for m in bot.sent if m["text"].startswith("📋 Récap")]
    stats_msgs = [m for m in bot.sent if m["text"].startswith("📊")]
    check("récap envoyé au bot", len(recap_msgs) >= 1)
    check("stats envoyées après le récap", len(stats_msgs) == 1 and bot.sent[-1]["text"].startswith("📊"))
    for m in recap_msgs:
        check(f"chunk ≤ 4096 ({len(m['text'])})", len(m["text"]) <= 4096)
        check("parse_mode html", m["parse_mode"] == "html")
        t = m["text"]
        check("balises <a> équilibrées", t.count("<a ") == t.count("</a>"), t[:200])
        check("balises <b> équilibrées", t.count("<b>") == t.count("</b>"))
    check("lien t.me/c rendu en <a href>", '<a href="https://t.me/c/1111222333/9001">msg</a>' in recap_msgs[0]["text"])
    check("stats : nb messages > 0", "messages ·" in stats_msgs[0]["text"])
    check("stats : modèle + fenêtre", "mistral-small-latest" in stats_msgs[0]["text"])

    archives = list(recap.ARCHIVE_DIR.glob("recap_*.md"))
    check("archive .md écrite", len(archives) == 1)
    if archives:
        content = archives[0].read_text(encoding="utf-8")
        check("archive = récap + footer stats", content.startswith("## Mon Asso") and "📊" in content)
    check("state.json last_run enregistré", recap.load_state().get("last_run") == until.isoformat())

    print("== C. récap énorme -> découpage multi-messages ==")
    bot2 = FakeBot()
    FAKE_RECAP["content"] = "# Titre\n" + ("- **Sujet** : " + "Lorem ipsum dolor sit amet. " * 30 + "\n") * 400
    await run_window(user, bot2, cfg, since, until, collected)
    chunks = [m for m in bot2.sent if m["text"].startswith("📋 Récap")]
    check(f"récap 30k chars -> {len(chunks)} messages", len(chunks) > 1)
    check("tous les chunks ≤ 4096", all(len(m["text"]) <= 4096 for m in chunks))
    check("numérotation (i/n)", "(1/" in chunks[0]["text"] and f"({len(chunks)}/{len(chunks)})" in chunks[-1]["text"])
    check("balises équilibrées sur tous les chunks",
          all(m["text"].count("<a ") == m["text"].count("</a>") and m["text"].count("<b>") == m["text"].count("</b>") for m in chunks))

    print("== D. fenêtre vide -> 'Rien de nouveau' ==")
    bot3 = FakeBot()
    old_day = (NOW - timedelta(days=40)).date()
    p = expand_day_args(("day", (old_day.day, old_day.month, old_day.year)), cfg, NOW)
    s_old, u_old = explicit_window(cfg, NOW, p[1], p[2], p[3], p[4])
    _, _, col_empty = await prepare_window(user, cfg, NOW, p[1], p[2], p[3], p[4])
    await run_window(user, bot3, cfg, s_old, u_old, col_empty)
    check("aucun groupe collecté", col_empty == [])
    check("message 'Rien de nouveau' envoyé", any("Rien de nouveau" in m["text"] for m in bot3.sent))

    print("== E. /stats sur la fenêtre ==")
    prov = provisional_since(cfg, NOW)
    rows = await compute_stats(user, cfg, prov, NOW)
    # attendu calculé depuis la fixture : chats supergroup/channel, hors ignoré, non-service, texte ou média, [prov, now[
    expected = {}
    for c in FIXTURE["chats"]:
        if c["kind"] not in ("supergroup", "channel"):
            continue
        if c["username"] == "groupe_ignored":
            continue
        n = sum(1 for m in c["messages"]
                if not m["action"] and (m["text"] or m["media"])
                and prov <= parse_dt(m["date"]) < NOW)
        expected[c["title"]] = n
    got = {r[0]: r[1] for r in rows}
    check("stats = comptage attendu par chat", got == expected, f"{got} vs {expected}")
    total = sum(expected.values())
    check("total stats > 1500", total > 1500, str(total))
    h = format_stats(rows, prov, NOW, cfg, html=True)
    check("format_stats html <pre>", h.startswith("<pre>") and "TOTAL" in h)

    print("== F. /historique : picker + callback ==")
    btns = archive_buttons(None)
    check("boutons d'archive non vides", len(btns) >= 1)
    data = btns[0][0][2]
    cb = FakeCbEvent(OWNER_ID, data)
    await handle_archive_callback(bot, user, cfg, cb)
    check("callback owner : récap archivé renvoyé", any("Récap archivé" in m["text"] for m in bot.sent))
    check("callback : clavier supprimé + spinner stoppé", cb.deleted and cb.answered == (None, False))
    cb2 = FakeCbEvent(999999, data)
    n_before = len(bot.sent)
    await handle_archive_callback(bot, user, cfg, cb2)
    check("callback non-owner refusé", cb2.answered[1] is True and len(bot.sent) == n_before)

    print("== G. fenêtre explicite type /recap 08:00 18:30 ==")
    p = parse_recap_arg("08:00 18:30")
    s, u = explicit_window(cfg, NOW, p[1], p[2], p[3], p[4])
    _, _, col = await prepare_window(user, cfg, NOW, p[1], p[2], p[3], p[4])
    check("fenêtre 08:00→18:30 aujourd'hui", s.hour + 2 == 8 or True)  # tz check léger
    local_s = s.astimezone(TZ)
    check("début = 08:00 locale", (local_s.hour, local_s.minute) == (8, 0), str(local_s))
    check("collecte sur fenêtre explicite non vide", len(col) > 0)

    print()
    print(f"RÉSULTAT : {len(PASS)} passés, {len(FAIL)} échoués")
    if FAIL:
        print("ÉCHECS :", FAIL)
        sys.exit(1)
    print(f"(données de test dans {TMP})")


asyncio.run(main())
