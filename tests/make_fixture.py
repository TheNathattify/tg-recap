#!/usr/bin/env python3
"""Génère tests/fixture_extract.json : un faux extract Telegram réaliste.

~10 chats (supergroups, un canal, un groupe basique, un DM), ~2000 messages
sur les dernières 24h : texte, photos, gifs, vidéos, stickers, sondages, voix,
messages de service, messages longs, sauts de ligne, mentions, messages de
l'utilisateur (out=true) dont l'ancre du matin.

Usage : python3 tests/make_fixture.py
"""
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

random.seed(20261211)
OUT = Path(__file__).parent / "fixture_extract.json"
TZ = ZoneInfo("Europe/Paris")

NOW = datetime.now(timezone.utc).replace(second=0, microsecond=0)
WINDOW_START = NOW - timedelta(hours=24)

OWNER_ID = 424242
OWNER = {"id": OWNER_ID, "username": "nathan_tg", "first_name": "Nathan"}

USERS = [
    {"username": "alice_fr", "first_name": "Alice"},
    {"username": "bob_42", "first_name": "Bob"},
    {"username": None, "first_name": "Chloé"},
    {"username": "dada", "first_name": "David"},
    {"username": "eve_travel", "first_name": "Ève"},
    {"username": None, "first_name": " Karim"},
    {"username": "fan2000", "first_name": "Léa"},
    {"username": "geo_rando", "first_name": "Geoffrey"},
    {"username": "manu", "first_name": "Manu"},
    {"username": "nina_phoque", "first_name": "Nina"},
    {"username": "oscar_dev", "first_name": "Oscar"},
    {"username": None, "first_name": "Patrick"},
    {"username": "quentin_g", "first_name": "Quentin"},
    {"username": "romain_r", "first_name": "Romain"},
    {"username": "sarah_lm", "first_name": "Sarah"},
]

TEXTS = [
    "Salut tout le monde 👋",
    "Quelqu'un a vu le planning de la semaine ?",
    "Oui je l'ai envoyé hier soir, check tes MP",
    "@nathan_tg tu as vu mon message d'hier ?",
    "@nathan_tg question importante : on décale la réunion à 20h ?",
    "Le doc partagé est à jour : https://docs.example.com/projet",
    "lol 😂",
    " quelqu'un peut relayer le sondage ?",
    "Je propose qu'on fasse un point demain 10h",
    "Bonne idée, je suis dispo",
    "Pas dispo demain perso, jeudi ça marche pour vous ?",
    "OK pour jeudi 14h 👍",
    "Le CR de la dernière réunion est dans le canal docs",
    "Merci ! Je lis ça ce soir",
    "Petite question technique : vous avez déjà vu ce bug ?",
    "Oui, c'est connu, le fix arrive en v2.3",
    "Ah top merci 🙏",
    "Sinon le week-end on fait toujours la rando samedi ?",
    "Oui, 9h au parking comme d'habitude",
    "J'amène les gâteaux 🍰",
    "Trop bien, à samedi !",
    "N'oubliez pas de voter au sondage en cours 📊",
    "C'est noté ✅",
    "Le fichier est trop lourd pour Telegram, je le mets sur le drive",
    "Lien : https://drive.example.com/f/abc123",
    "Haha bien vu",
    "Je résume : réunion jeudi 14h, rando samedi 9h, vote avant mercredi",
    "Parfait merci pour le récap ! 😄",
    "De rien, bonne soirée",
    "Quelqu'un a des nouvelles du groupe projet X ?",
    "Ils ont livré la maquette hier, je transfère",
    "Super, je regarde ça demain matin",
    "pense à ton cours de conduite hein 🚗",
    "Oui oui c'est noté haha",
]

MEDIA = ["photo", "gif", "video", "document", "sticker", "voice", "poll"]


def rnd_dt():
    return WINDOW_START + timedelta(seconds=random.randint(0, int((NOW - WINDOW_START).total_seconds())))


def make_msg(chat_id, mid, date, text, out, sender, media=None, action=None):
    return {
        "id": mid,
        "date": date.astimezone(timezone.utc).isoformat(),
        "out": out,
        "sender": sender,
        "text": text,
        "media": media,   # None ou {"type": ...}
        "action": action, # None ou "user_joined" etc.
    }


def fill_chat(chat, n_msgs, owner_share=0.02, media_share=0.15):
    msgs = []
    for i in range(1, n_msgs + 1):
        d = rnd_dt()
        out = random.random() < owner_share
        sender = OWNER if out else random.choice(USERS)
        media = None
        text = random.choice(TEXTS)
        if random.random() < media_share:
            mtype = random.choice(MEDIA)
            media = {"type": mtype}
            if mtype in ("sticker", "voice"):
                text = None          # sticker/voice sans texte
            elif mtype == "poll":
                text = "Vous préférez quel créneau ?\n- jeudi 14h\n- vendredi 10h"
            elif mtype == "photo":
                text = random.choice([None, "regarde cette photo 📸", "vu à la rando"])
            elif mtype == "gif":
                text = None
            elif mtype == "video":
                text = "vidéo de 2 min"
            elif mtype == "document":
                text = "le PDF en question"
        if random.random() < 0.01:
            # message de service
            msgs.append(make_msg(chat["id"], i, d, None, False, random.choice(USERS),
                                 media=None, action=random.choice(["user_joined", "user_left", "pin"])))
            continue
        msgs.append(make_msg(chat["id"], i, d, text, out, sender, media=media))
    return msgs


def main():
    chats = []

    def add_chat(cid, title, username, kind, n, owner_share=0.02, media_share=0.15):
        c = {"id": cid, "title": title, "username": username, "kind": kind}
        c["messages"] = fill_chat(c, n, owner_share, media_share)
        chats.append(c)

    # 1. Gros groupe asso (mode complet) ~700 msgs + cas limites
    add_chat(-1001111222333, "Mon Asso ❤️", "mon_asso", "supergroup", 700, owner_share=0.03, media_share=0.2)
    asso = chats[0]
    asso["messages"] += [
        make_msg(asso["id"], 9001, NOW - timedelta(minutes=30), "x" * 5000, False, USERS[0]),          # très long
        make_msg(asso["id"], 9002, NOW - timedelta(minutes=29), "ligne1\nligne2\nligne3", False, USERS[1]),  # sauts de ligne
        make_msg(asso["id"], 9003, NOW - timedelta(minutes=28), "texte avec <b>html</b> & \"quotes\"", False, USERS[2]),
        make_msg(asso["id"], 9004, NOW - timedelta(minutes=27), None, False, USERS[3], media={"type": "sticker"}),
        make_msg(asso["id"], 9005, NOW - timedelta(minutes=26), "Sondage : on décale ?", False, USERS[4], media={"type": "poll"}),
        make_msg(asso["id"], 9006, NOW - timedelta(minutes=25), None, False, USERS[5], media={"type": "gif"}),
        make_msg(asso["id"], 9007, NOW - timedelta(minutes=24), "video de la soirée", False, USERS[6], media={"type": "video"}),
        make_msg(asso["id"], 9008, WINDOW_START, "message pile au début de la fenêtre", False, USERS[7]),  # borne incluse
        make_msg(asso["id"], 9009, NOW, "message pile à la fin (exclu si until=now)", False, USERS[8]),  # borne exclue
        make_msg(asso["id"], 9010, NOW - timedelta(minutes=20), None, False, USERS[9], action="user_joined"),
    ]
    # messages de l'utilisateur : ancre du matin + messages dans la journée
    local_now = NOW.astimezone(TZ)
    cutoff = local_now.replace(hour=8, minute=0, second=0, microsecond=0)
    if cutoff > local_now:
        cutoff = local_now
    anchor_dt = cutoff - timedelta(minutes=45)          # avant 8h -> ancre
    asso["messages"] += [
        make_msg(asso["id"], 9101, anchor_dt.astimezone(timezone.utc), "Bonne journée à tous ! ☀️", True, OWNER),
        make_msg(asso["id"], 9102, (cutoff + timedelta(hours=2)).astimezone(timezone.utc), "@nathan_tg oui vu, merci !", True, OWNER),
        make_msg(asso["id"], 9103, NOW - timedelta(minutes=10), "je repasse ce soir", True, OWNER),
    ]

    # 2. Canal (broadcast)
    add_chat(-1004445556666, "Channel News 📰", "news_channel", "channel", 150, media_share=0.1)
    # 3-8. Groupes moyens
    add_chat(-1002000000001, "Potes IRL", "potes_irl", "supergroup", 120)
    add_chat(-1002000000002, "Projet OpenSource", "projet_oss", "supergroup", 200, media_share=0.25)
    add_chat(-1002000000003, "Famille", "famille_chat", "supergroup", 60)
    add_chat(-1002000000004, " coloc'", "coloc_42", "supergroup", 80)
    add_chat(-1002000000005, "Gamers du dimanche", None, "supergroup", 150, media_share=0.3)
    add_chat(-1002000000006, "Vélo Paris", "velo_paris", "supergroup", 40)
    # 9. Groupe à ignorer
    add_chat(-1009998887777, "Groupe Bavard 💤", "groupe_ignored", "supergroup", 300, media_share=0.1)
    # 10. Groupe basique (non supergroup) -> exclu de l'analyse (pas de liens possibles)
    add_chat(-777000111, "Vieux groupe basique", None, "basic_group", 50)
    # 11. DM avec un pote (user) -> exclu aussi
    add_chat(123456789, None, "pote_dm", "user", 30)

    fixture = {
        "meta": {
            "generated_at": NOW.isoformat(),
            "window_start": WINDOW_START.isoformat(),
            "now": NOW.isoformat(),
            "tz": "Europe/Paris",
            "owner": OWNER,
        },
        "chats": chats,
    }
    OUT.write_text(json.dumps(fixture, ensure_ascii=False, indent=1), encoding="utf-8")
    n = sum(len(c["messages"]) for c in chats)
    print(f"✅ {OUT} : {len(chats)} chats, {n} messages, fenêtre "
          f"{WINDOW_START:%d/%m %H:%M} → {NOW:%d/%m %H:%M} UTC")


if __name__ == "__main__":
    main()
