#!/usr/bin/env python3
"""
tg-recap — Récap de tes groupes Telegram par Mistral AI, livré dans le chat
privé d'un bot Telegram (le bot n'est JAMAIS ajouté aux groupes).

Modes :
  python recap.py                          -> récap sur la fenêtre par défaut (voir ci-dessous)
  python recap.py --from 08:00 --to 14:00  -> récap entre deux heures aujourd'hui
  python recap.py --dry-run                -> affiche le récap en terminal, n'envoie rien
  python recap.py --login                  -> login interactif Telethon (une seule fois)
  python recap.py --listen                -> bot actif en privé : /recap, /recap 08:00 18:30, /help

Fenêtre par défaut : on fait l'extract COMPLET de tous les chats entre hier
à RECAP_AT (18h30 la veille) et maintenant ; dans cet extract, tous TES
messages sont repérés et l'ancre = ton dernier message avant 8h00. Si tu
n'as rien envoyé avant 8h00 (ou pas du tout), fallback = hier 18h30.

Lecture : ta propre session Telethon (lecture seule sur les groupes).
Livraison : un bot Telegram (TG_BOT_TOKEN, créé via @BotFather) qui ne parle
qu'à toi (MY_USER_ID) en message privé. Sans TG_BOT_TOKEN, repli sur tes
Saved Messages. Archive Markdown dans recaps/ dans tous les cas.
"""

import argparse
import asyncio
import html as html_mod
import json
import logging
import os
import re
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from telethon import TelegramClient, events

try:
    from telethon import Button
except ImportError:  # selon les versions de Telethon
    from telethon.tl.custom import Button

BASE_DIR = Path(__file__).resolve().parent
# RECAP_DATA_DIR (variable d'environnement réelle, ex. conteneur Docker) :
# déporte .env, state.json, recaps/ et les sessions vers un volume persistant.
DATA_DIR = Path(os.environ.get("RECAP_DATA_DIR") or BASE_DIR)
ENV_FILE = DATA_DIR / ".env"
STATE_FILE = DATA_DIR / "state.json"
ARCHIVE_DIR = DATA_DIR / "recaps"

# Limite réelle Telegram : 4096 caractères par message. On découpe à 4000
# pour laisser une marge au préfixe "📋 Récap (i/n)".
TELEGRAM_MSG_LIMIT = 4096
SPLIT_LIMIT = 4000

# Retry API Mistral (backoff exponentiel 2s, 4s).
MISTRAL_ATTEMPTS = 3

# Heure du récap quotidien et heure de coupure pour l'ancre ("avant 8h00").
DEFAULT_RECAP_AT = "18:30"
ANCHOR_HOUR = 8

log = logging.getLogger("tg-recap")


# --------------------------------------------------------------------------
# Configuration — charge .env (pas besoin de python-dotenv)
# --------------------------------------------------------------------------

def load_env(path: Path = ENV_FILE) -> None:
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            # commentaires inline : tout ce qui suit " #" est ignoré
            value = value.split(" #", 1)[0].strip().strip('"').strip("'")
            os.environ.setdefault(key.strip(), value)


def _csv(name: str):
    return [c.strip() for c in os.environ.get(name, "").split(",") if c.strip()]


class Config:
    """Configuration validée ; quitte proprement si des secrets manquent."""

    REQUIRED = ("TG_API_ID", "TG_API_HASH", "MISTRAL_API_KEY")

    def __init__(self):
        load_env()
        missing = [k for k in self.REQUIRED if not os.environ.get(k)]
        if missing:
            sys.exit(
                "Variables manquantes : " + ", ".join(missing)
                + f" — renseigne-les dans {ENV_FILE} (voir .env.example)."
            )
        self.tg_api_id = int(os.environ["TG_API_ID"])
        self.tg_api_hash = os.environ["TG_API_HASH"]
        self.mistral_api_key = os.environ["MISTRAL_API_KEY"]

        # Bot de livraison (chat privé uniquement, jamais dans les groupes).
        self.bot_token = os.environ.get("TG_BOT_TOKEN", "")
        self.bot_session = str(DATA_DIR / "recap_bot.session")

        # Groupes : RECAP_CHATS = liste blanche (vide = tous les groupes/canaux
        # avec activité) ; RECAP_IGNORE_CHATS = ignorés ; RECAP_FULL_CHATS =
        # résumés en mode "complet" (tout), les autres en mode "sélectif".
        # Chaque entrée : @username, ID numérique (-100...), ou titre exact.
        self.chats = _csv("RECAP_CHATS")
        self.ignore_chats = _csv("RECAP_IGNORE_CHATS")
        self.full_chats = _csv("RECAP_FULL_CHATS")

        self.my_user_id = os.environ.get("MY_USER_ID")  # ton ID : seul toi peux commander le bot
        # Modèle par défaut si l'extract rentre dans son contexte, sinon modèle
        # "big" (contexte plus grand, plus cher). Ex. small=256k, large=1M tokens.
        self.model = os.environ.get("MISTRAL_MODEL", "mistral-small-latest")
        self.model_big = os.environ.get("MISTRAL_MODEL_BIG", "mistral-large-latest")
        self.ctx_default = int(os.environ.get("MISTRAL_CTX_DEFAULT", "256000"))
        self.ctx_big = int(os.environ.get("MISTRAL_CTX_BIG", "1000000"))
        # Seuil (tokens estimés) au-delà duquel on passe au modèle big :
        # en dessous le petit modèle résume bien, au-dessus il liste les messages.
        self.big_threshold = int(os.environ.get("MISTRAL_BIG_THRESHOLD_TOKENS", "40000"))
        self.mistral_reserve = int(os.environ.get("MISTRAL_RESERVE_TOKENS", "8000"))  # system + sortie
        # Plafonds de sécurité TRÈS hauts (aucune perte par défaut) : si un chat
        # dépasse vraiment ça, un warning est logué. La vraie limite est le
        # contexte du modèle -> géré par résumé en plusieurs passes (map-reduce).
        self.max_msgs_per_chat = int(os.environ.get("RECAP_MAX_MSGS", "100000"))
        self.max_chars_per_chat = int(os.environ.get("RECAP_MAX_CHARS", "3800000"))
        # /stats : plafond de messages parcourus par chat pour le comptage.
        self.stats_max = int(os.environ.get("RECAP_STATS_MAX", "20000"))
        self.timezone = os.environ.get("RECAP_TZ", "Europe/Paris")
        self.recap_at = os.environ.get("RECAP_AT", DEFAULT_RECAP_AT)
        # Nb de chats lus en parallèle (extract + stats).
        self.parallel = max(1, int(os.environ.get("RECAP_PARALLEL", "5")))
        # Nb max de topics (sujets) lus par groupe forum.
        self.max_topics = max(1, int(os.environ.get("RECAP_MAX_TOPICS", "50")))

        session = os.environ.get("SESSION_NAME", "recap_session")
        # Path("/a") / "/b" == "/b" : compatible avec un SESSION_NAME absolu.
        self.session = str(DATA_DIR / session)

    @property
    def session_file(self) -> Path:
        return Path(self.session + ".session")


def make_user_client(cfg: Config) -> TelegramClient:
    """Client sur TON compte (lecture seule des groupes)."""
    # flood_sleep_threshold : Telethon attend au lieu de lever FloodWait sur les gros scans.
    return TelegramClient(cfg.session, cfg.tg_api_id, cfg.tg_api_hash,
                          flood_sleep_threshold=60)


def make_bot_client(cfg: Config):
    """Client du bot de livraison (chat privé uniquement), ou None sans token.
    Le token du bot se passe à start(bot_token=...), PAS au constructeur
    (sinon Telethon tente un login utilisateur avec le token comme api_hash)."""
    if not cfg.bot_token:
        return None
    return TelegramClient(cfg.bot_session, cfg.tg_api_id, cfg.tg_api_hash,
                           flood_sleep_threshold=60)


async def start_bot(bot, cfg: Config):
    await bot.start(bot_token=cfg.bot_token)


# Commandes visibles dans le menu "/" de Telegram (setMyCommands), avec descriptions.
BOT_COMMANDS = [
    ("start", "Démarrer le bot (verrouille le chat privé sur ton compte)"),
    ("help", "Afficher l'aide complète"),
    ("recap", "Récap : /recap · /recap 08:00 18:30 · /recap 16/05 · /recap 08/05 09:00 10/05 18:30 · /recap 10/05 18:30 = archive"),
    ("stats", "Stats des messages : /stats · /stats 7 · /stats 16/05 · /stats 08/05 10/05"),
    ("historique", "Récaps archivés : sélectionne par boutons cliquables"),
    ("groupes", "Statut d'analyse des groupes : clique pour changer (⬜ sélectif → 🟦 complet → 🟥 ignoré)"),
]


async def set_bot_commands(bot, cfg=None):
    """Enregistre les commandes + descriptions du menu '/' (Bot API setMyCommands).

    Scope = "all private chats" (BotCommandScopeUsers) : le menu '/' n'apparaît
    QUE dans les DM (jamais dans les groupes/admins), et on ne touche pas au
    scope 'default' ni aux autres scopes configurés dans BotFather.
    (Testé contre l'API réelle : scope PeerUser -> PeerIdInvalidError côté bot,
    BotCommandScopeUsers accepté.)"""
    from telethon.tl import functions as tl_functions, types as tl_types
    cmds = [tl_types.BotCommand(cmd, desc) for cmd, desc in BOT_COMMANDS]
    scope_cls = (getattr(tl_types, "BotCommandScopeUsers", None)      # layers récents
                 or getattr(tl_types, "BotCommandScopeAllPrivateChats", None)
                 or tl_types.BotCommandScopeDefault)
    await bot(tl_functions.bots.SetBotCommandsRequest(
        scope=scope_cls(), lang_code="", commands=cmds))
    log.info("Commandes du menu '/' enregistrées (scope=%s) : %s",
             scope_cls.__name__, ", ".join(c for c, _ in BOT_COMMANDS))


# --------------------------------------------------------------------------
# État persistant (state.json) : owner du bot + dernier récap envoyé
# --------------------------------------------------------------------------

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def get_owner_id(cfg: Config):
    """ID Telegram autorisé à parler au bot : MY_USER_ID, sinon owner appris au /start."""
    if cfg.my_user_id:
        return int(cfg.my_user_id)
    return load_state().get("owner_id")


def ensure_owner(cfg: Config, sender_id: int, raw_text: str):
    """Retourne l'owner_id si sender_id est autorisé, sinon None.
    Sans MY_USER_ID, le premier /start verrouille le bot sur cet utilisateur."""
    oid = get_owner_id(cfg)
    if oid is not None:
        return oid if sender_id == oid else None
    if raw_text.strip().startswith("/start"):
        state = load_state()
        state["owner_id"] = sender_id
        save_state(state)
        log.warning("Bot verrouillé sur l'utilisateur %s — fixe MY_USER_ID dans .env pour ne plus dépendre de ça.", sender_id)
        return sender_id
    return None


# --------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------

SYSTEM_PROMPT = """Tu es l'assistant de récapitulation Telegram de {owner}.
On te fournit, pour chaque groupe, les messages de la période au format :
[id] heure - Pseudo: texte <lien>
"Pseudo (moi)" = message écrit par {owner} lui-même (à ne pas résumer, voir règles).
"↩[id] Pseudo: « extrait »" = le message est une RÉPONSE au message [id] (extrait fourni).
Chaque groupe est annoté d'un mode : [complet] ou [sélectif].

Rédige un récap en Markdown, en français, structuré ainsi :

## <Nom> ([mode])
(<Nom> = un groupe/canal, ou "Groupe › Sujet" pour un topic de forum)
- **HH:MM — Sujet / fil de discussion** : 1 à 3 phrases résumant la CONVERSATION
  en tes propres mots. Chaque bullet = UN fil (regroupe les messages liés par ↩
  et par proximité horaire), JAMAIS un message isolé.
  Liste les fils DANS L'ORDRE CHRONOLOGIQUE, préfixés de leur heure (HH:MM) ou
  plage (HH:MM à HH:MM) quand un fil s'étale.
  INTERDIT de recopier ou lister les messages un par un (pas de "16:45 — pseudo : texte").
  Compresse : ~10 bullets max par section ; si un même sujet revient en plusieurs
  fils, fusionne-les en un seul bullet.
  Si un point mérite d'être lu ou mérite une réponse, cite le lien du message
  clé au format [msg](https://t.me/c/<id>/<message_id>) en reprenant
  EXACTEMENT l'id fourni entre crochets.
- Termine chaque groupe par exactement une de ces deux lignes :
  → À lire / répondre : <quoi et lien>
  → Rien d'urgent.

Règles strictes :
- Les messages annotés "(moi)" sont ceux de {owner} : NE les résume PAS, il les
  connaît déjà. Le récap porte sur ce que les AUTRES ont dit : sujets lancés,
  infos partagées, décisions, questions ouvertes, points qui ont fait réagir.
  Exception : retiens un fil lancé par {owner} si les autres y ont réagi de
  façon importante, ou si quelqu'un lui a répondu / cité / interpelé.
- Mode [complet] (ex. le groupe de l'asso de {owner}) : résume TOUTES les
  conversations, même courtes — {owner} y est impliqué à 100%.
- Mode [sélectif] : ne retiens que ce qui mérite une lecture/réponse ou un
  sujet vraiment intéressant ; ignore le bavardage sans substance.
- Un message annoté ↩[id] est une RÉPONSE : résume la CONVERSATION (question +
  réponses enchaînées), jamais le message isolé.
- UNE section ## par groupe fourni, dans tous les cas — même si tu conclus
  "Rien d'urgent". Ne JAMAIS omettre un groupe de la liste fournie.
- Situe les conversations dans le temps : heure exacte (HH:MM) + "cette nuit",
  "ce matin", "il y a X min" quand c'est parlant.
- Le récap doit être un RÉSUMÉ, pas une retranscription : ne garde que ce qui a
  un intérêt (décision, question ouverte, info utile, débat). Les vœux,
  réactions, partages de médias sans commentaire se résument en UNE bullet
  ("vœux de Noël échangés", "photos partagées") ou sont omis en [sélectif].
- Un message annoté "(doublon — déjà couvert dans «...»" est un cross-post :
  IGNORE-le, il est déjà résumé dans l'autre section.
- Un lien [msg](...) doit TOUJOURS utiliser un id présent dans les messages
  fournis DANS LA MÊME SECTION (## <Groupe>) : un lien placé dans la section
  d'un groupe ne doit JAMAIS pointer vers un message d'un autre chat.
  Format EXACT attendu : [msg](https://t.me/c/<id_sans_-100>/<message_id>)
  Exemple concret : [msg](https://t.me/c/1001234567890/24262)
  INTERDIT : [texte]([24262]) ou toute URL qui n'est pas un https://t.me/c/...
  N'invente jamais d'id, de lien, de pseudo ou de fait.
- Mets en tête du récap les groupes contenant "À lire / répondre".
- Signale explicitement si {owner} est cité, interpelé (pseudo, diminutif
  évident, réponse à son message) ou si une question lui est directement posée.
- Reste factuel et compact."""

USER_PROMPT = """Voici les messages du {from_h} au {to_h} ({hours} h).
Nous sommes le {now_h} (heure locale) : tu peux situer les échanges
("cette nuit", "ce matin", "il y a X min", "hier soir"...).
{owner} est le propriétaire du compte.

{contexte}"""


# --------------------------------------------------------------------------
# Fenêtres temporelles
# --------------------------------------------------------------------------

def parse_hhmm(s: str) -> time:
    try:
        h, m = s.split(":")
        h, m = int(h), int(m)
    except ValueError:
        raise ValueError(f"heure invalide {s!r} (attendu HH:MM, ex. 08:00)")
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"heure invalide {s!r} (attendu HH:MM, ex. 08:00)")
    return time(h, m)


def resolve_day(day, today: date) -> date:
    """(jour, mois, année|None) -> date. Année None = année en cours, avec
    repli sur l'année précédente si la date est dans le futur (31/12 vu en
    janvier -> 31/12 de l'an dernier)."""
    d, mo, y = day
    year = y or today.year
    dt = date(year, mo, d)  # lève ValueError si invalide
    if y is None and dt > today:
        dt = date(year - 1, mo, d)
    return dt


def explicit_window(cfg: Config, now: datetime, from_s: str, to_s: str,
                    from_day=None, to_day=None):
    """Fenêtre explicite (heure locale).

    - Sans dates : les deux heures aujourd'hui ; si début > fin, c'est une
      fenêtre de nuit -> début HIER, fin AUJOURD'HUI (ex. 22:00 06:00).
    - Avec dates (JJ/MM[/AAAA]) : datetime complet, ex. week-end complet
      08/05 09:00 -> 10/05 18:30. Si fin < début, la fin est décalée d'un jour.
    """
    tz = ZoneInfo(cfg.timezone)
    local = now.astimezone(tz)
    today = local.date()
    fd = resolve_day(from_day, today) if from_day else today
    td = resolve_day(to_day, today) if to_day else today
    f = datetime.combine(fd, parse_hhmm(from_s), tzinfo=tz)
    t = datetime.combine(td, parse_hhmm(to_s), tzinfo=tz)
    now_utc = now.astimezone(timezone.utc)
    if t < f:
        if from_day is None and to_day is None:
            f -= timedelta(days=1)  # fenêtre de nuit : début hier, fin aujourd'hui
        elif to_day is not None and from_day != to_day:
            # deux dates incohérentes (ex. 18/12 05/01 vu le 20/12) : on ne peut
            # pas demander de date future -> le DÉBUT repasse à l'année précédente
            fd = date(fd.year - 1, fd.month, fd.day)
            f = datetime.combine(fd, parse_hhmm(from_s), tzinfo=tz)
            while t <= f:
                t += timedelta(days=1)
        else:
            while t <= f:  # même date, heures inversées : la fin passe au lendemain
                t += timedelta(days=1)
    elif f > now_utc:
        f -= timedelta(days=1)  # début dans le futur aujourd'hui -> fenêtre d'hier
    # jamais de futur : début et fin au maximum "maintenant"
    f_utc = min(f, now_utc).astimezone(timezone.utc)
    t_utc = min(t, now_utc).astimezone(timezone.utc)
    if t_utc < f_utc:
        t_utc = f_utc
    return f_utc, t_utc


def provisional_since(cfg: Config, now: datetime) -> datetime:
    """Début de l'extract complet (et fallback) : hier à l'heure du récap
    (RECAP_AT, ex. 18h30 la veille)."""
    tz = ZoneInfo(cfg.timezone)
    rt = parse_hhmm(cfg.recap_at)
    local = now.astimezone(tz)
    return (local.replace(hour=rt.hour, minute=rt.minute, second=0, microsecond=0)
            - timedelta(days=1)).astimezone(timezone.utc)


def anchor_cutoff(cfg: Config, now: datetime) -> datetime:
    """Coupure 'avant 8h00' aujourd'hui (heure locale) ; si le run a lieu
    avant 8h00, la coupure est 'maintenant'."""
    tz = ZoneInfo(cfg.timezone)
    local = now.astimezone(tz)
    c = local.replace(hour=ANCHOR_HOUR, minute=0, second=0, microsecond=0)
    if c > local:
        c = local
    return c.astimezone(timezone.utc)


def apply_anchor(collected, cfg: Config, now: datetime):
    """Ancre depuis l'extract complet : parmi tous les messages envoyés par
    l'utilisateur dans l'extract, l'ancre = le dernier avant 8h00.

    Retourne (since, collected filtré à [ancre, fin]). Si aucun message de
    l'utilisateur n'est avant 8h00 (ou pas du tout) : fallback = hier RECAP_AT.
    """
    prov = provisional_since(cfg, now)
    cutoff = anchor_cutoff(cfg, now)
    tz = ZoneInfo(cfg.timezone)
    own = [d for (_, _, _, own_dates) in collected for d in own_dates]
    before = [d for d in own if d < cutoff]
    if not before:
        log.info("Aucun de tes messages avant %dh00 dans l'extract : ancre = hier %s (repli).",
                 ANCHOR_HOUR, prov.astimezone(tz).strftime("%d/%m %H:%M"))
        return prov, collected
    anchor = max(before)
    log.info("Ancre : ton dernier message avant %dh00 = %s",
             ANCHOR_HOUR, anchor.astimezone(tz).strftime("%d/%m %H:%M"))
    kept_all = []
    for name, mode, entries, own_dates in collected:
        kept = [(d, l, o) for (d, l, o) in entries if d >= anchor]
        if kept:
            kept_all.append((name, mode, kept, own_dates))
    return anchor, kept_all


# --------------------------------------------------------------------------
# Collecte
# --------------------------------------------------------------------------

def message_link(entity, msg_id) -> str:
    """Lien direct vers un message : supergroupes/canaux (Channel) uniquement.

    Telethon donne l'id NU (positif) des Channel ; on tolère aussi l'ancienne
    forme -100... Les groupes basiques (Chat) n'ont pas de lien par message.
    """
    if entity is None:
        return ""
    if not (getattr(entity, "megagroup", False) or getattr(entity, "broadcast", False)):
        return ""  # groupe basique : pas de lien direct
    cid = str(getattr(entity, "id", ""))
    if cid.startswith("-100"):
        cid = cid[4:]
    elif cid.startswith("-"):
        return ""
    return f"https://t.me/c/{cid}/{msg_id}"


def _norm(s) -> str:
    """Normalise pour le matching : casse, @, apostrophes courbes -> droit."""
    return (s or "").lower().lstrip("@").replace("’", "'").replace("‘", "'").replace("`", "'")


def chat_matches(spec: str, entity) -> bool:
    """Match un sélecteur (@username, ID, ou titre exact, insensible à la casse
    et aux apostrophes courbes)."""
    s = _norm(spec)
    uname = _norm(getattr(entity, "username", None))
    title = _norm(getattr(entity, "title", None))
    sid = str(getattr(entity, "id", ""))
    return s in (uname, sid, title)


async def list_topics(client: TelegramClient, entity, limit: int):
    """Topics (sujets) d'un groupe forum, via messages.GetForumTopicsRequest."""
    from telethon.tl import functions as tl_functions
    res = await client(tl_functions.messages.GetForumTopicsRequest(
        peer=entity, offset_date=None, offset_id=0, offset_topic=0, limit=limit))
    return list(res.topics)


async def fetch_chat(client: TelegramClient, entity, since: datetime, until: datetime, cfg: Config,
                     reply_to=None):
    """Extract d'un chat (ou d'un topic si reply_to) sur [since, until].

    Retourne (nom, entries, own_dates, parts) où entries = [(date, ligne, out), ...]
    en ordre chronologique, own_dates = dates des messages envoyés par
    l'utilisateur (pour l'ancre), et parts = {msg_id: (prefix, text, suffix)}
    pour reconstruire une ligne (dédup cross-chat). entries = None si rien.
    Borné à RECAP_MAX_MSGS messages et RECAP_MAX_CHARS caractères PAR CHAT.

    Approche sûre : on itère depuis `until` vers le passé (offset_date),
    on ne garde que les messages dans [since, until], puis on inverse.
    offset_date permet de viser une fenêtre passée (vacances, week-end…),
    pas seulement les MAX derniers messages du chat.
    """
    name = (getattr(entity, "title", None)
            or getattr(entity, "username", None)
            or str(entity))
    entries = []   # (date, ligne, out)
    own_dates = []
    parts = {}     # msg_id -> (prefix, text, suffix)
    total_chars = 0
    raw = []
    async for msg in client.iter_messages(
            entity, reply_to=reply_to,
            offset_date=until + timedelta(seconds=1),
            limit=cfg.max_msgs_per_chat):
        if msg.date < since:
            break  # ordre décroissant : tout le reste est hors fenêtre
        if msg.date >= until:
            continue  # borne de fin EXCLUSIVE : fenêtre [since, until[
        if msg.action or (not msg.text and not msg.media):
            continue
        if total_chars >= cfg.max_chars_per_chat:
            log.warning("Chat %s tronqué à %d caractères.", name, total_chars)
            break
        raw.append(msg)
    raw.reverse()  # ordre chronologique
    by_id = {m.id: m for m in raw}

    def pseudo_of(m):
        who = m.sender
        return (getattr(who, "username", None)
                or (getattr(who, "first_name", "") or "").strip()
                or "inconnu")

    for msg in raw:
        hour = msg.date.astimezone(ZoneInfo(cfg.timezone)).strftime("%H:%M")
        text = (msg.text or "").replace("\n", " ")
        if msg.media:
            text = (text + " [média]").strip()
        if len(text) > 400:
            text = text[:400] + "…"
        link = message_link(entity, msg.id)
        suffix = f" <{link}>" if link else ""
        marker = " (moi)" if msg.out else ""
        # Réponse : on annote ↩[id_parent] avec un extrait du parent quand il
        # est dans la fenêtre, pour que l'IA voie la conversation, pas un message isolé.
        rid = getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None)
        if rid:
            parent = by_id.get(rid)
            if parent is not None:
                ptxt = ((parent.text or "[média]").replace("\n", " "))[:80]
                reply = f" ↩[{rid}] {pseudo_of(parent)}: «{ptxt}»"
            else:
                reply = f" ↩[{rid}]"
        else:
            reply = ""
        prefix = f"{pseudo_of(msg)}{marker}{reply}"
        parts[msg.id] = (prefix, text, suffix)
        total_chars += len(text)
        entries.append((msg.date,
                        f"[{msg.id}] {hour} - {prefix}: {text}{suffix}",
                        bool(msg.out)))
        if msg.out:
            own_dates.append(msg.date)
    return name, (entries or None), own_dates, parts


async def resolve_chats(client: TelegramClient, cfg: Config, include_ignored: bool = False):
    if cfg.chats:
        # liste blanche : on résout les identifiants (en parallèle)
        sem = asyncio.Semaphore(cfg.parallel)

        async def resolve(chat):
            async with sem:
                try:
                    return await client.get_entity(chat)
                except Exception as e:
                    log.warning("Chat %s introuvable : %s", chat, e)
                    return None

        entities = [e for e in await asyncio.gather(*(resolve(c) for c in cfg.chats))
                    if e is not None]
    else:
        # tous les groupes/canaux : les dialogs ont déjà l'entité
        entities = []
        async for dialog in client.iter_dialogs():
            ent = dialog.entity
            if getattr(ent, "megagroup", False) or getattr(ent, "broadcast", False):
                entities.append(ent)
    # Groupes à ignorer
    if include_ignored:
        return entities
    kept = [e for e in entities
            if not any(chat_matches(spec, e) for spec in cfg.ignore_chats)]
    ignored = len(entities) - len(kept)
    if ignored:
        names = [getattr(e, "title", None) or str(e.id) for e in entities
                 if any(chat_matches(spec, e) for spec in cfg.ignore_chats)]
        log.info("%d groupe(s) ignoré(s) (RECAP_IGNORE_CHATS) : %s", ignored, ", ".join(names))
    return kept


async def collect(client: TelegramClient, cfg: Config, since: datetime, until: datetime):
    """Extract complet sur [since, until], en parallèle (RECAP_PARALLEL).

    Groupes forums -> un bloc par TOPIC (section "Groupe › Sujet") ;
    autres groupes/canaux -> un bloc par chat. Les MP (users) ne sont jamais lus.
    Retourne [(nom, mode, entries, own_dates), ...] — entries non vide seulement.
    """
    entities = await resolve_chats(client, cfg)
    jobs = []  # (nom_affiché, entity, topic_id ou None)
    for e in entities:
        title = getattr(e, "title", None) or getattr(e, "username", None) or str(e.id)
        if getattr(e, "forum", False):
            try:
                topics = await list_topics(client, e, cfg.max_topics)
            except Exception as ex:
                log.warning("Topics de %s illisibles (%s) -> groupe entier.", title, ex)
                topics = []
            if topics:
                for t in topics:
                    ttitle = (getattr(t, "title", None) or f"topic {t.id}")[:60]
                    jobs.append((f"{title} › {ttitle}", e, t.id))
            else:
                jobs.append((title, e, None))  # pas de topics -> groupe entier
        else:
            jobs.append((title, e, None))

    sem = asyncio.Semaphore(cfg.parallel)
    # Les topics de forum passent par GetRepliesRequest : en parallèle, Telegram
    # renvoie un flood wait (~30s) à chaque appel. On les sérialise + étale.
    topic_sem = asyncio.Semaphore(1)

    async def one(job):
        display, ent, tid = job
        is_topic = tid is not None
        if is_topic:
            await topic_sem.acquire()
            await asyncio.sleep(1.2)  # étale les GetRepliesRequest
        try:
            async with sem:
                try:
                    return job, await fetch_chat(client, ent, since, until, cfg, reply_to=tid)
                except Exception as e:
                    log.warning("Impossible de lire %s : %s", display, e)  # on continue
                    return None
        finally:
            if is_topic:
                topic_sem.release()

    results = await asyncio.gather(*(one(j) for j in jobs))
    items = []  # (display, mode, entries, own_dates, parts)
    for res in results:
        if not res:
            continue
        (display, ent, _tid), (_fname, entries, own_dates, parts) = res
        if entries:
            mode = "complet" if any(chat_matches(s, ent) for s in cfg.full_chats) else "sélectif"
            items.append((display, mode, entries, own_dates, parts))
    items = dedupe_across_chats(items)
    collected = []
    for display, mode, entries, own_dates, _parts in items:
        collected.append((display, mode, entries, own_dates))
        log.info("Extract : %s [%s] — %d messages.", display, mode, len(entries))
    return collected


def _norm_text(t: str) -> str:
    return re.sub(r"\s+", " ", (t or "").lower()).strip()


def dedupe_across_chats(items):
    """Un même texte posté dans plusieurs chats (annonce cross-postée canal +
    topic, forward…) n'est gardé en entier que là où se trouve L'ORIGINAL =
    le message le PLUS ANCIEN (comparaison des dates). Dans les autres chats,
    la ligne devient '(doublon — original dans «...»)' pour que le récap ne
    le répète pas dans chaque section."""
    # passe 1 : indexer les textes -> occurrences (date, chat, msg_id)
    index = {}
    for display, _mode, entries, _own, parts in items:
        for (d, line, _o) in entries:
            mid = int(re.match(r"\[(\d+)\]", line.strip()).group(1))
            text = parts[mid][1]
            nt = _norm_text(text)
            if len(nt) >= 20 and "[média]" not in text:
                index.setdefault(nt, []).append((d, display, mid))
    # original par texte = occurrence la plus ancienne, s'il y a plusieurs chats
    # (si plusieurs chats ont la MÊME date minimale = cross-post simultané :
    # on garde les deux, on n'annote rien)
    orig_of_nt = {}
    for nt, occ in index.items():
        if len({disp for (_d, disp, _m) in occ}) > 1:
            d0, disp0, _m0 = min(occ, key=lambda x: x[0])
            orig_of_nt[nt] = (disp0, d0)
    # passe 2 : réécrire les lignes des doublons (copie STRICTEMENT plus récente
    # que l'original, dans un autre chat)
    out = []
    for display, mode, entries, own_dates, parts in items:
        new_entries = []
        for (d, line, o) in entries:
            m = re.match(r"\[(\d+)\] (\d{2}:\d{2}) - ", line.strip())
            mid, hour = int(m.group(1)), m.group(2)
            prefix, text, suffix = parts[mid]
            nt = _norm_text(text)
            if (nt in orig_of_nt and len(nt) >= 20 and "[média]" not in text):
                disp0, d0 = orig_of_nt[nt]
                if disp0 != display and d > d0:
                    text = f"(doublon — original dans «{disp0}», message le plus ancien)"
                    line = f"[{mid}] {hour} - {prefix}: {text}{suffix}"
            new_entries.append((d, line, o))
        out.append((display, mode, new_entries, own_dates, parts))
    return out


# --------------------------------------------------------------------------
# Résumé via Mistral (avec retry + backoff)
# --------------------------------------------------------------------------

def pick_model(cfg: Config, contexte_chars: int):
    """Choisit le modèle et le mode selon la taille de l'extract.

    Retourne (modèle, tokens_estimés, chunked) :
    - rentre dans le modèle par défaut -> (model, est, False)
    - dépasse mais rentre dans le modèle big -> (model_big, est, False)
    - dépasse même le big -> (model_big, est, True) : résumé en plusieurs
      passes (map-reduce), AUCUNE troncature de l'extrait.
    """
    est = contexte_chars // 4 + cfg.mistral_reserve  # ~4 caractères/token
    # Au-delà du seuil, le petit modèle a tendance à lister au lieu de résumer :
    # on passe sur le gros modèle (meilleure tenue des longs extraits).
    if est <= min(cfg.ctx_default, cfg.big_threshold):
        return cfg.model, est, False
    if est <= cfg.ctx_big:
        log.warning("Extract ~%d tokens > seuil %d -> modèle big %s.",
                    est, cfg.big_threshold, cfg.model_big)
        return cfg.model_big, est, False
    log.warning("Extract ~%d tokens > contexte de %s (%d) -> %s en plusieurs passes (map-reduce).",
                est, cfg.model_big, cfg.ctx_big, cfg.model_big)
    return cfg.model_big, est, True


def chunk_blocks(blocks, chunk_chars: int):
    """Découpe les blocs (un par groupe) en morceaux <= chunk_chars, sans
    perdre une seule ligne : un bloc trop gros est découpé par lignes, avec
    son en-tête répété et marqué '(suite)'."""
    chunks, cur, cur_len = [], [], 0
    for block in blocks:
        if len(block) <= chunk_chars:
            if cur_len + len(block) + 2 > chunk_chars and cur:
                chunks.append("\n\n".join(cur))
                cur, cur_len = [], 0
            cur.append(block)
            cur_len += len(block) + 2
        else:
            if cur:
                chunks.append("\n\n".join(cur))
                cur, cur_len = [], 0
            header, _, body = block.partition("\n")
            lines = body.splitlines()
            piece = header + "\n"
            for ln in lines:
                if len(piece) + len(ln) + 1 > chunk_chars:
                    chunks.append(piece)
                    piece = header + " (suite)\n"
                piece += ln + "\n"
            if piece.strip():
                chunks.append(piece)
    if cur:
        chunks.append("\n\n".join(cur))
    return chunks


MERGE_PROMPT = """Voici {n} résumés PARTIELS d'un même extrait Telegram, couvrant des morceaux
successifs (chronologiques) de la période du {from_h} au {to_h}.
{owner} est le propriétaire du compte.

Fusionne-les en UN seul récap final :
- UNE section ## par groupe (fusionne les morceaux d'un même groupe),
- ordre chronologique conservé (HH:MM — sujet),
- ne perds AUCUN sujet des partiels ; dédoublonne les redites,
- chaque section se termine par "→ À lire / répondre : ..." ou "→ Rien d'urgent."

{partiels}"""


async def call_mistral(cfg: Config, model: str, messages) -> str:
    """Appel Mistral avec retry + backoff. Retourne le contenu texte."""
    try:
        from mistralai.client import Mistral  # mistralai >= 2.x (v3)
    except ImportError:
        from mistralai import Mistral  # mistralai 1.x
    mistral = Mistral(api_key=cfg.mistral_api_key)
    last_err = None
    for attempt in range(1, MISTRAL_ATTEMPTS + 1):
        try:
            resp = await asyncio.to_thread(
                mistral.chat.complete,
                model=model, messages=messages, temperature=0.3,
            )
            return getattr(resp.choices[0].message, "content", "") or ""
        except Exception as e:
            last_err = e
            log.warning("API Mistral en échec (tentative %d/%d) : %s",
                        attempt, MISTRAL_ATTEMPTS, e)
            if attempt < MISTRAL_ATTEMPTS:
                await asyncio.sleep(2 ** attempt)  # backoff : 2s, 4s
    raise RuntimeError(
        f"API Mistral indisponible après {MISTRAL_ATTEMPTS} tentatives : {last_err}"
    )


async def summarize(client: TelegramClient, cfg: Config, collected, since: datetime, until: datetime):
    """Retourne (recap_markdown, modèle_utilisé, tokens_estimés).

    Si l'extrait dépasse le contexte du plus gros modèle, il est résumé en
    plusieurs passes (un appel par morceau, puis fusion) : aucun message n'est
    tronqué."""
    me = await client.get_me()
    owner = me.username or (me.first_name or "moi")
    tz = ZoneInfo(cfg.timezone)
    hours = (until - since).total_seconds() / 3600

    blocks = []
    for name, mode, entries, _own in collected:
        lines = [line for (_d, line, _o) in entries]
        blocks.append(f"### Groupe : {name} [{mode}]\n" + "\n".join(lines))
    contexte = "\n\n".join(blocks)

    model, est_tokens, chunked = pick_model(cfg, len(contexte))
    log.info("Modèle retenu : %s (~%d tokens estimés, mode %s).",
             model, est_tokens, "multi-passes" if chunked else "direct")

    def user_msg(contexte_txt):
        return USER_PROMPT.format(
            from_h=since.astimezone(tz).strftime("%d/%m %H:%M"),
            to_h=until.astimezone(tz).strftime("%d/%m %H:%M"),
            now_h=until.astimezone(tz).strftime("%d/%m %H:%M"),
            hours=f"{hours:g}", owner=owner, contexte=contexte_txt)

    system_msg = {"role": "system", "content": SYSTEM_PROMPT.format(owner=owner)}

    if not chunked:
        content = await call_mistral(cfg, model, [
            system_msg, {"role": "user", "content": user_msg(contexte)}])
        return content, model, est_tokens

    # Mode multi-passes : budget par morceau (marge pour system + sortie)
    chunk_chars = max(50_000, (cfg.ctx_big - cfg.mistral_reserve - 150_000) * 4)
    chunks = chunk_blocks(blocks, chunk_chars)
    log.info("Résumé en %d passe(s) (~%d caractères/passe max).", len(chunks), chunk_chars)
    partiels = []
    for i, ch in enumerate(chunks, 1):
        log.info("Passe %d/%d (%d caractères)…", i, len(chunks), len(ch))
        part = await call_mistral(cfg, model, [
            system_msg, {"role": "user", "content": user_msg(ch)}])
        partiels.append(f"--- Morceau {i}/{len(chunks)} ---\n{part}")
    merge_user = MERGE_PROMPT.format(
        n=len(chunks),
        from_h=since.astimezone(tz).strftime("%d/%m %H:%M"),
        to_h=until.astimezone(tz).strftime("%d/%m %H:%M"),
        owner=owner,
        partiels="\n\n".join(partiels))
    content = await call_mistral(cfg, model, [
        system_msg, {"role": "user", "content": merge_user}])
    return content, model, est_tokens


# --------------------------------------------------------------------------
# Formatage + livraison
# --------------------------------------------------------------------------

# Archive disque : Markdown tel quel. Livraison Telegram : HTML (parse_mode
# "html" du Bot API) pour un vrai rendu gras + liens cliquables. Pas de titres
# en HTML Telegram : les titres Markdown deviennent du gras.

TITLE_RE = re.compile(r"^#{1,6}\s+(.+)$", re.M)
BOLD_RE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__", re.S)
ITALIC_RE = re.compile(r"(?<![\*_])\*([^*\n]+)\*(?![\*_])|(?<![\*_])_([^_\n]+)_(?![\*_])")
LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)]+)\)")


def md_for_telegram(text: str) -> str:
    """Markdown legacy Telethon (repli Saved Messages) : titres -> gras."""
    return TITLE_RE.sub(r"**\1**", text)


def md_to_html(text: str) -> str:
    """Markdown -> HTML Telegram (parse_mode='html'). Échappe d'abord le HTML."""
    t = html_mod.escape(text, quote=False)
    t = TITLE_RE.sub(lambda m: f"<b>{m.group(1)}</b>", t)
    t = BOLD_RE.sub(lambda m: f"<b>{m.group(1) or m.group(2)}</b>", t)
    t = ITALIC_RE.sub(lambda m: f"<i>{m.group(1) or m.group(2)}</i>", t)
    t = LINK_RE.sub(r'<a href="\2">\1</a>', t)
    t = re.sub(r"(?m)^\s*-\s+", "• ", t)  # puces -> "• " (texte)
    return t


# --- réparation des liens du récap (post-IA) ---

MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]*)\)")


def build_link_map(collected) -> dict:
    """msg_id -> lien t.me/c/... réel, reconstruit depuis les lignes de l'extract."""
    m = {}
    for (_n, _mo, entries, _o) in collected:
        for (_d, line, _o2) in entries:
            idm = re.match(r"\[(\d+)\]", line.strip())
            lm = re.search(r"https://t\.me/c/\d+/\d+", line)
            if idm and lm:
                m[idm.group(1)] = lm.group(0)
    return m


def fix_links(recap_md: str, collected) -> str:
    """Répare les liens du récap généré par l'IA, PAR SECTION : un
    [texte](url) dans une section '## <Groupe>' ne doit pointer QUE vers un
    message de CE groupe/sujet. Un lien vers un message d'un AUTRE chat
    (hors sujet dans la section) est supprimé (texte seul) ; un mauvais chat
    est corrigé uniquement si le message appartient bien à la section."""
    section_msgs = {}   # nom affiché -> {msg_id: lien complet}
    for (name, _mode, entries, _o) in collected:
        m = section_msgs.setdefault(name, {})
        for (_d, line, _o2) in entries:
            idm = re.match(r"\[(\d+)\]", line.strip())
            lm = re.search(r"https://t\.me/c/\d+/\d+", line)
            if idm and lm:
                m[idm.group(1)] = lm.group(0)
    parent_msgs = {}    # groupe parent -> messages (pour les sections "Groupe › Sujet")
    for name, m in section_msgs.items():
        parent_msgs.setdefault(name.split(" › ")[0], {}).update(m)
    id_to_link = build_link_map(collected)
    known_full = set(id_to_link.values())

    current = None  # section courante reconnue (None = repli global)

    def section_map():
        if current is None:
            return None
        merged = dict(parent_msgs.get(current.split(" › ")[0], {}))
        merged.update(section_msgs.get(current, {}))
        return merged

    def repl(m):
        text, url = m.group(1), m.group(2).strip()
        sec = section_map()
        lm = re.fullmatch(r"https://t\.me/c/(\d+)/(\d+)", url)
        if lm:
            full = f"https://t.me/c/{lm.group(1)}/{lm.group(2)}"
            if full in known_full:
                # lien valide globalement : OK seulement si le message
                # appartient à la section courante
                if sec is None or full in sec.values():
                    return m.group(0)
                return text  # message d'un autre chat -> hors sujet ici
            if sec is not None:
                if lm.group(2) in sec:                    # mauvais chat, bon message de la section
                    return f"[{text}]({sec[lm.group(2)]})"
                return text                              # message hors section -> pas de lien
            if lm.group(2) in id_to_link:                # repli hors section reconnue
                return f"[{text}]({id_to_link[lm.group(2)]})"
            return text
        bm = re.fullmatch(r"\[?(\d+)\]?", url)          # forme [texte]([24262])
        if bm and bm.group(1) in id_to_link:
            if sec is None:
                return f"[{text}]({id_to_link[bm.group(1)]})"
            if bm.group(1) in sec:
                return f"[{text}]({sec[bm.group(1)]})"
            return text
        return text

    out = []
    for line in recap_md.splitlines():
        hm = re.match(r"^#{1,6}\s+(.*)$", line)
        if hm:
            name = re.sub(r"\s*[\(\[]?(complet|sélectif)[\)\]]?\s*$", "", hm.group(1).strip())
            current = name if (name in section_msgs
                               or name.split(" › ")[0] in parent_msgs) else None
        out.append(MD_LINK_RE.sub(repl, line))
    return "\n".join(out)


HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$")


def ensure_all_sections(recap_md: str, collected) -> str:
    """Filet de sécurité : chaque groupe fourni doit avoir sa section '##'.
    Si l'IA en a oublié, on ajoute une section minimale (Rien d'urgent)."""
    heads = set()
    for line in recap_md.splitlines():
        m = HEADING_RE.match(line)
        if m:
            name = re.sub(r"\s*[\(\[]?(complet|sélectif)[\)\]]?\s*$", "", m.group(1).strip())
            heads.add(name)
            heads.add(name.split(" › ")[0])  # un topic couvre aussi son groupe parent
    missing = [name for (name, _mode, _e, _o) in collected if name not in heads]
    if missing:
        log.warning("Sections absentes du récap, ajoutées en fallback : %s", missing)
        recap_md = recap_md.rstrip() + "\n\n" + "\n\n".join(
            f"## {name}\n→ Rien d'urgent." for name in missing) + "\n"
    return recap_md


def _cut_point(line: str, limit: int) -> int:
    """Dernier espace avant `limit` qui ne soit pas à l'intérieur d'une balise
    HTML (<...>) — évite de couper un <a href="..."> en deux."""
    cut = line.rfind(" ", 0, limit)
    while cut > 0 and line[:cut].count("<") != line[:cut].count(">"):
        cut = line.rfind(" ", 0, cut)
    return cut if cut > 0 else limit


def split_message(text: str, limit: int = SPLIT_LIMIT):
    """Découpe `text` en morceaux de <= `limit` caractères.

    Coupe d'abord sur les sauts de ligne ; une ligne trop longue est coupée à
    la dernière espace hors balise avant la limite.
    """
    parts = []
    current = ""
    for line in text.splitlines():
        while len(line) > limit:
            cut = _cut_point(line, limit)
            parts.append(line[:cut])
            line = line[cut:].lstrip()
        if len(current) + len(line) + 1 > limit:
            if current:
                parts.append(current)
            current = ""
        current += line + "\n"
    if current:
        parts.append(current)
    return parts


async def ensure_bot_reachable(bot, cfg: Config):
    """Vérifie que le bot connaît ton compte (sinon: envoyer /start au bot)."""
    oid = get_owner_id(cfg)
    if bot is None or oid is None:
        return
    try:
        await bot.get_entity(oid)
    except ValueError:
        raise RuntimeError(
            "Le bot ne peut pas encore t'écrire : ouvre le chat privé du bot "
            "dans Telegram et clique sur /start (ou envoie /start), puis réessaie."
        )


async def send_text(user_client, bot, cfg: Config, text: str, html: bool = True):
    """Envoie un message court : chat privé du bot (HTML) si possible, sinon Saved Messages."""
    oid = get_owner_id(cfg)
    if bot is not None and oid:
        await bot.send_message(oid, text, parse_mode="html" if html else None,
                               link_preview=False)
    else:
        target = int(cfg.my_user_id) if cfg.my_user_id else "me"
        await user_client.send_message(target, text, link_preview=False)


async def deliver(user_client, bot, cfg: Config, recap_md: str, title: str = "📋 Récap"):
    """Envoie le récap : chat privé du bot en HTML, repli Saved Messages en Markdown."""
    oid = get_owner_id(cfg)
    if bot is not None and oid:
        chunks = split_message(md_to_html(recap_md), SPLIT_LIMIT) or [""]
        for i, chunk in enumerate(chunks, 1):
            prefix = (f"{title} ({i}/{len(chunks)})\n\n" if len(chunks) > 1
                      else f"{title}\n\n")
            msg = prefix + chunk.strip()
            if len(msg) > TELEGRAM_MSG_LIMIT:
                raise RuntimeError(f"Message trop long ({len(msg)} > {TELEGRAM_MSG_LIMIT})")
            await bot.send_message(oid, msg, parse_mode="html", link_preview=False)
        log.info("Récap envoyé dans le chat privé du bot (%d message(s)).", len(chunks))
    else:
        target = int(cfg.my_user_id) if cfg.my_user_id else "me"
        chunks = split_message(md_for_telegram(recap_md), SPLIT_LIMIT) or [""]
        for i, chunk in enumerate(chunks, 1):
            prefix = (f"{title} ({i}/{len(chunks)})\n\n" if len(chunks) > 1
                      else f"{title}\n\n")
            msg = prefix + chunk.strip()
            if len(msg) > TELEGRAM_MSG_LIMIT:
                raise RuntimeError(f"Message trop long ({len(msg)} > {TELEGRAM_MSG_LIMIT})")
            await user_client.send_message(target, msg, link_preview=False)
        log.info("Récap envoyé dans les Saved Messages (%d message(s)).", len(chunks))


# --------------------------------------------------------------------------
# Édition live du statut des groupes (commande /groupes, boutons inline)
# --------------------------------------------------------------------------

MODE_EMOJI = {"sélectif": "⬜", "complet": "🟦", "ignoré": "🟥"}
NEXT_MODE = {"sélectif": "complet", "complet": "ignoré", "ignoré": "sélectif"}


def group_mode(cfg: Config, entity) -> str:
    if any(chat_matches(s, entity) for s in cfg.ignore_chats):
        return "ignoré"
    if any(chat_matches(s, entity) for s in cfg.full_chats):
        return "complet"
    return "sélectif"


def write_env_key(key: str, value: str) -> None:
    """Réécrit une ligne KEY=value dans le .env (persistance)."""
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    out, done = [], False
    for line in lines:
        if line.strip().startswith(key + "="):
            out.append(f"{key}={value}")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{key}={value}")
    ENV_FILE.write_text("\n".join(out) + "\n", encoding="utf-8")


def update_group_mode(cfg: Config, chat_id, mode: str) -> None:
    """Met à jour le statut d'un groupe : os.environ + .env + cfg en mémoire."""
    sid = str(chat_id)

    def edit_list(key, add):
        cur = [x.strip() for x in os.environ.get(key, "").split(",") if x.strip()]
        cur = [x for x in cur if x != sid]
        if add:
            cur.append(sid)
        os.environ[key] = ",".join(cur)
        write_env_key(key, os.environ[key])
        return cur

    cfg.ignore_chats = edit_list("RECAP_IGNORE_CHATS", mode == "ignoré")
    cfg.full_chats = edit_list("RECAP_FULL_CHATS", mode == "complet")
    log.info("Groupe %s -> %s (persisté dans .env)", sid, mode)


def group_buttons(entities, cfg: Config):
    """Boutons inline des groupes avec leur statut actuel ; clic = cycle de statut."""
    buttons = []
    for e in entities:
        mode = group_mode(cfg, e)
        name = (getattr(e, "title", None) or getattr(e, "username", None) or str(e.id))[:28]
        buttons.append([Button.inline(f"{MODE_EMOJI[mode]} {name}",
                                       data=f"grp:{e.id}".encode("utf-8"))])
    return buttons


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------

class Reporter:
    """Progression des étapes : toujours en log ; + UN SEUL message Telegram
    édité au fur et à mesure si un canal d'envoi est fourni (chat privé du
    bot pendant un /recap). finish() supprime ce message pour ne laisser que
    le récap final."""

    def __init__(self, send=None):
        self._send = send  # callable async (str) -> Message
        self._msg = None

    async def step(self, n: int, total: int, text: str):
        line = f"⏳ Étape {n}/{total} — {text}"
        log.info("Étape %d/%d — %s", n, total, text)
        if self._send is None:
            return
        try:
            if self._msg is None:
                self._msg = await self._send(line)
            else:
                await self._msg.edit(line)
        except Exception as e:
            log.warning("Envoi de la progression impossible : %s", e)

    async def finish(self):
        """Supprime le message de progression (il ne reste que le récap)."""
        if self._msg is not None:
            try:
                await self._msg.delete()
            except Exception as e:
                log.warning("Suppression du message de progression impossible : %s", e)
            self._msg = None


async def prepare_window(user_client, cfg: Config, now: datetime, from_s=None, to_s=None,
                       from_day=None, to_day=None, reporter: Reporter = None):
    """Retourne (since, until, collected).

    - --from/--to (+ --from-date/--to-date) : fenêtre explicite.
    - défaut : extract COMPLET entre hier RECAP_AT et now, puis ancre sur tes
      propres messages de l'extract (dernier avant 8h00, fallback hier RECAP_AT).
    """
    reporter = reporter or Reporter()
    if from_s and to_s:
        since, until = explicit_window(cfg, now, from_s, to_s, from_day, to_day)
        tz = ZoneInfo(cfg.timezone)
        await reporter.step(1, 4, "récupération des messages "
                              f"({since.astimezone(tz):%d/%m %H:%M} → {until.astimezone(tz):%d/%m %H:%M})…")
        collected = await collect(user_client, cfg, since, until)
        await reporter.step(2, 4, "analyse : fenêtre explicite (pas d'ancre)")
        return since, until, collected
    until = now
    prov = provisional_since(cfg, now)
    await reporter.step(1, 4, f"récupération de l'extract complet (depuis hier {cfg.recap_at})…")
    collected = await collect(user_client, cfg, prov, until)
    await reporter.step(2, 4, "analyse de l'extract : recherche de ton dernier message avant 8h00…")
    since, collected = apply_anchor(collected, cfg, now)
    return since, until, collected


# Vitesse de lecture silencieuse moyenne pour l'estimation "temps de lecture".
READING_WPM = 200


REPLY_ANNOT_RE = re.compile(r" ↩\[\d+\][^:]*: «[^»]*»")  # annotation réponse (pas du contenu lu)


def extract_stats(collected):
    """Stats de l'extract : (nb messages, nb mots, minutes de lecture ~).
    L'annotation de réponse ↩[id] … « extrait » est exclue du comptage."""
    msgs = sum(len(entries) for (_, _, entries, _) in collected)
    words = sum(len(REPLY_ANNOT_RE.sub("", line).split())
                for (_, _, entries, _) in collected for (_, line, _) in entries)
    return msgs, words, words / READING_WPM


async def run_window(user_client, bot, cfg: Config, since: datetime, until: datetime,
                     collected, dry_run: bool = False, reporter: Reporter = None):
    reporter = reporter or Reporter()
    tz = ZoneInfo(cfg.timezone)
    label = f"{since.astimezone(tz):%d/%m %H:%M} → {until.astimezone(tz):%H:%M}"
    if not collected:
        msg = f"📋 Rien de nouveau à résumer ({label})."
        if dry_run:
            print(msg)
        else:
            await send_text(user_client, bot, cfg, msg)
        return
    log.info("%d groupe(s) à résumer (%s).", len(collected), label)
    await reporter.step(3, 4, "récap par l'IA (Mistral : choix du modèle selon la taille de l'extract)…")
    recap, model_used, est_tokens = await summarize(user_client, cfg, collected, since, until)
    recap = fix_links(recap, collected)  # répare les liens t.me/c/ inventés ou faux
    recap = ensure_all_sections(recap, collected)  # aucun groupe oublié

    # Stats du récap : nb messages, nb mots, temps de lecture normale estimé.
    msgs, words, minutes = extract_stats(collected)
    stats_line = (f"📊 {msgs} messages · {words} mots · lecture normale ~{minutes:.0f} min"
                  f" · fenêtre {label} · modèle {model_used} (~{est_tokens} tokens)")
    log.info(stats_line)
    await reporter.step(4, 4, "finalisation : archive Markdown + conversion + envoi…")

    if dry_run:
        print(recap)
        print(stats_line)
    else:
        # Archive Markdown complète (avec liens t.me/c/...) + footer stats
        ARCHIVE_DIR.mkdir(exist_ok=True)
        stamp = until.astimezone(tz).strftime("%Y-%m-%d_%H%M")
        (ARCHIVE_DIR / f"recap_{stamp}.md").write_text(
            recap + "\n\n---\n" + stats_line + "\n", encoding="utf-8")
        await deliver(user_client, bot, cfg, recap)
        await send_text(user_client, bot, cfg, stats_line)
        state = load_state()
        state["last_run"] = until.isoformat()
        save_state(state)


HELP_TEXT = """📋 Commandes (/recap = analyse ; aucune date dans le futur, max = maintenant) :
/stats [N | JJ/MM | JJ/MM JJ/MM | HH:MM HH:MM] — compte les messages à lire sur la période (défaut : 24h), pour estimer taille/coût du récap :
/recap — fenêtre par défaut (ancre = ton dernier message avant 8h00 ; repli : hier {at})
/recap 16/05 — TOUTE la journée du 16/05 [00:00 → 17/05 00:00[
/recap 08:00 18:30 — aujourd'hui 08:00 → 18:30 (si début > fin : début HIER, fin AUJOURD'HUI, ex. 22:00 06:00 = cette nuit)
/recap 08/05 09:00 18:30 — le 08/05 de 09:00 à 18:30
/recap 08/05 09:00 10/05 18:30 — du 08/05 09:00 au 10/05 18:30 (JJ/MM[/AAAA], week-end…)
/recap 08/05 10/05 — du 08/05 00:00 au 11/05 00:00 (jours entiers, fin exclue)
/recap 10/05 18:30 — récap ARCHIVÉ du 10/05 à 18h30
/historique — sélection interactive (boutons) des derniers récaps archivés
/groupes — statut d'analyse de chaque groupe (clique : ⬜ sélectif → 🟦 complet → 🟥 ignoré), persisté dans .env
/help — cette aide
Le récap quotidien part à {at}."""

TOKEN_TIME = r"\d{1,2}:\d{2}"
TOKEN_DATE = r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?"


def parse_date(s: str):
    """'JJ/MM' ou 'JJ/MM/AAAA' -> (jour, mois, année|None)."""
    m = re.fullmatch(TOKEN_DATE, s)
    if not m:
        raise ValueError(f"date invalide {s!r} (attendu JJ/MM ou JJ/MM/AAAA)")
    d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
    year = int(y) if y else None
    if year is not None and year < 100:
        year += 2000
    return (d, mo, year)


def parse_recap_arg(arg: str):
    """Analyse l'argument de /recap :
    ''                              -> ('window', None, None, None, None)  (défaut)
    '08:00 18:30'                   -> ('window', from, to, None, None)       (aujourd'hui)
    '16/05'                         -> ('day', (j,m,a))                      (toute la journée)
    '08/05 10/05'                   -> ('days', d1, d2)                       (jours entiers)
    '10/05 18:30'                   -> ('archive', (j,m,a), 'HH:MM')         (relecture archivée)
    '08/05 09:00 18:30'             -> ('window', 09:00, 18:30, d, d)        (une date, 2 heures)
    '08/05 09:00 10/05/2026 18:30'  -> ('window', 09:00, 18:30, d1, d2)      (datetime complet)
    """
    arg = (arg or "").strip()
    if not arg:
        return ("window", None, None, None, None)
    toks = arg.split()
    is_t = [bool(re.fullmatch(TOKEN_TIME, t)) for t in toks]
    is_d = [bool(re.fullmatch(TOKEN_DATE, t)) for t in toks]
    if len(toks) == 2 and all(is_t):
        return ("window", toks[0], toks[1], None, None)
    if len(toks) == 1 and is_d[0]:
        return ("day", parse_date(toks[0]))
    if len(toks) == 2 and all(is_d):
        return ("days", parse_date(toks[0]), parse_date(toks[1]))
    if len(toks) == 2 and is_d[0] and is_t[1]:
        return ("archive", parse_date(toks[0]), toks[1])
    if len(toks) == 3 and is_d[0] and is_t[1] and is_t[2]:
        d = parse_date(toks[0])
        return ("window", toks[1], toks[2], d, d)
    if len(toks) == 4 and is_d[0] and is_t[1] and is_d[2] and is_t[3]:
        return ("window", toks[1], toks[3], parse_date(toks[0]), parse_date(toks[2]))
    return None


def _day_tuple(d: date):
    return (d.day, d.month, d.year)


def expand_day_args(parsed, cfg: Config, now: datetime):
    """'day' / 'days' -> fenêtre ('window', 00:00, 00:00, d1, d2) sur des jours
    entiers : [d 00:00, d+1 00:00[ — jamais de date future (resolve_day)."""
    tz = ZoneInfo(cfg.timezone)
    today = now.astimezone(tz).date()
    if parsed[0] == "day":
        d1 = resolve_day(parsed[1], today)
        d2 = d1 + timedelta(days=1)
        return ("window", "00:00", "00:00", _day_tuple(d1), _day_tuple(d2))
    if parsed[0] == "days":
        d1 = resolve_day(parsed[1], today)
        d2 = resolve_day(parsed[2], today) + timedelta(days=1)
        return ("window", "00:00", "00:00", _day_tuple(d1), _day_tuple(d2))
    return parsed


def archive_buttons(day: date = None, limit: int = 25):
    """Boutons inline des récaps archivés : les `limit` plus récents (day=None)
    ou ceux d'un jour précis. Callback data : b"arch:<AAAA-MM-JJ>_<HHMM>"."""
    if day is not None:
        files = sorted(ARCHIVE_DIR.glob(f"recap_{day:%Y-%m-%d}_*.md"), reverse=True)[:50]
    else:
        files = sorted(ARCHIVE_DIR.glob("recap_*.md"), reverse=True)[:limit]
    buttons = []
    for f in files:
        dpart, tpart = f.stem[len("recap_"):].split("_")  # "2026-05-10", "1830"
        label = f"{dpart[8:10]}/{dpart[5:7]} {tpart[:2]}:{tpart[2:]}"
        buttons.append([Button.inline(label, data=f"arch:{dpart}_{tpart}".encode("utf-8"))])
    return buttons


async def send_archive_picker(bot, event, day: date = None):
    """Affiche le sélecteur interactif de récaps archivés (boutons inline)."""
    buttons = archive_buttons(day)
    if not buttons:
        txt = "Aucun récap archivé." if day is None else f"Aucun récap archivé le {day:%d/%m/%Y}."
        await event.reply(txt)
        return
    txt = "📅 Choisis un récap :" if day is None else f"📅 Récaps du {day:%d/%m/%Y} — choisis :"
    await event.reply(txt, buttons=buttons)


async def handle_archive_callback(bot, user_client, cfg: Config, event):
    """Clic sur un bouton d'archive : envoie le récap choisi, supprime le sélecteur."""
    oid = get_owner_id(cfg)
    if oid is None or event.sender_id != oid:
        await event.answer("⛔ Bot verrouillé : configure MY_USER_ID ou fais /start.", alert=True)
        return
    data = event.data.decode("utf-8")           # "arch:2026-05-10_1830"
    inner = data[len("arch:"):]                   # "2026-05-10_1830"
    f = ARCHIVE_DIR / f"recap_{inner}.md"
    if not f.exists():
        await event.answer("Ce récap n'existe plus.", alert=True)
        return
    await event.answer()                          # stoppe le spinner du bouton
    try:
        await event.delete()                      # supprime le clavier
    except Exception:
        pass
    dpart, tpart = inner.split("_")
    label = f"{dpart[8:10]}/{dpart[5:7]}/{dpart[:4]} {tpart[:2]}:{tpart[2:]}"
    await deliver(user_client, bot, cfg, f.read_text(encoding="utf-8"),
                  title=f"📋 Récap archivé ({label})")


async def compute_stats(client: TelegramClient, cfg: Config, since: datetime, until: datetime):
    """Compte les messages (non-service, avec texte ou média) par chat sur
    [since, until[ — en parallèle (RECAP_PARALLEL).
    Retourne [(nom, n, caractères, tronqué), ...]."""
    entities = await resolve_chats(client, cfg)
    sem = asyncio.Semaphore(cfg.parallel)

    async def one(entity):
        name = (getattr(entity, "title", None)
                or getattr(entity, "username", None) or str(entity))
        async with sem:
            try:
                n = 0
                chars = 0
                trunc = False
                last_date = None
                async for msg in client.iter_messages(
                        entity, offset_date=until + timedelta(seconds=1),
                        limit=cfg.stats_max):
                    if msg.date < since:
                        break
                    if msg.date >= until:
                        continue
                    if msg.action or (not msg.text and not msg.media):
                        continue
                    n += 1
                    chars += len(msg.message or "")
                    last_date = msg.date
                if n >= cfg.stats_max and last_date is not None and last_date >= since:
                    trunc = True  # il reste probablement des messages plus anciens
                return (name, n, chars, trunc)
            except Exception as e:
                log.warning("Stats : chat %s illisible : %s", name, e)
                return None

    return [r for r in await asyncio.gather(*(one(e) for e in entities)) if r is not None]


def format_stats(rows, since: datetime, until: datetime, cfg: Config, html: bool = True) -> str:
    """Tableau de stats en texte aligné ; en HTML : bloc <pre> échappé."""
    tz = ZoneInfo(cfg.timezone)
    days = max((until - since).total_seconds() / 86400, 1e-9)
    out = [f"📊 Stats [{since.astimezone(tz):%d/%m %H:%M} → {until.astimezone(tz):%d/%m %H:%M}]"
           f"  ({days:.1f} j)"]
    out.append(f"{'groupe':<26}{'msgs':>9}{'/jour':>8}{'lus*':>8}{'caractères':>12}")
    total = 0
    total_chars = 0
    for name, n, chars, trunc in sorted(rows, key=lambda r: -r[1]):
        per = n / days
        lus = min(n, cfg.max_msgs_per_chat)
        nm = (name[:25] + "…") if len(name) > 26 else name
        n_str = f"≥{n}" if trunc else str(n)
        out.append(f"{nm:<26}{n_str:>9}{per:>8.0f}{lus:>8}{chars:>12}")
        total += n
        total_chars += chars
    out.append(f"{'TOTAL':<26}{total:>9}{total / days:>8.0f}{'':>8}{total_chars:>12}")
    out.append(f"* lus = min(msgs, RECAP_MAX_MSGS={cfg.max_msgs_per_chat}) ; ≥ = tronqué à RECAP_STATS_MAX={cfg.stats_max}")
    out.append("Estimation tokens ≈ caractères / 4 ; total prompt = somme de tous les groupes.")
    body = "\n".join(out)
    return "<pre>" + html_mod.escape(body, quote=False) + "</pre>" if html else body


async def send_archived(bot, user_client, cfg: Config, event, day, hm):
    """/recap 10/05 18:30 -> envoi direct ; /recap 10/05 -> sélecteur interactif du jour."""
    tz = ZoneInfo(cfg.timezone)
    today = datetime.now(tz).date()
    try:
        target = resolve_day(day, today)
    except ValueError:
        await event.reply(f"❌ Date invalide : {day} (attendu JJ/MM ou JJ/MM/AAAA)")
        return
    if hm:
        t = parse_hhmm(hm)
        f = ARCHIVE_DIR / f"recap_{target:%Y-%m-%d}_{t.hour:02d}{t.minute:02d}.md"
        if not f.exists():
            await event.reply(f"❌ Pas de récap archivé le {target:%d/%m/%Y} à {hm}.",
                              buttons=archive_buttons(target))
            return
        await deliver(user_client, bot, cfg, f.read_text(encoding="utf-8"),
                      title=f"📋 Récap archivé ({target:%d/%m/%Y} {hm})")
        return
    await send_archive_picker(bot, event, day=target)


def register_bot_handlers(bot, user_client, cfg: Config):
    """Commandes du bot en chat privé : /start, /help, /recap [HH:MM HH:MM]."""

    def allowed(event) -> bool:
        return ensure_owner(cfg, event.sender_id, event.raw_text or "") == event.sender_id

    @bot.on(events.NewMessage(pattern=r"^/start\b"))
    async def _start(event):
        if not allowed(event):
            return
        await event.reply("Démarré ✅ 🤖  (/help pour la liste des commandes)")

    @bot.on(events.NewMessage(pattern=r"^/help\b"))
    async def _help(event):
        if not allowed(event):
            return
        await event.reply(HELP_TEXT.format(at=cfg.recap_at))

    @bot.on(events.NewMessage(pattern=r"^/stats\b\s*(.*)$"))
    async def _stats(event):
        if not allowed(event):
            return
        now = datetime.now(timezone.utc)
        arg = (event.pattern_match.group(1) or "").strip()
        try:
            if not arg or arg.isdigit():
                hours = 24 if not arg else int(arg) * 24
                since, until = now - timedelta(hours=hours), now
            else:
                p = parse_recap_arg(arg)
                if p is None or p[0] == "archive":
                    raise ValueError("usage")
                p = expand_day_args(p, cfg, now)
                since, until = explicit_window(cfg, now, p[1], p[2], p[3], p[4])
        except ValueError:
            await event.reply("❌ Usage : /stats [N jours | JJ/MM | JJ/MM JJ/MM | HH:MM HH:MM]"
                              "  (défaut : 24 dernières heures)")
            return
        await event.reply("⏳ Comptage des messages…")
        rows = await compute_stats(user_client, cfg, since, until)
        oid = get_owner_id(cfg)
        if bot is not None and oid:
            await bot.send_message(oid, format_stats(rows, since, until, cfg, html=True),
                                   parse_mode="html", link_preview=False)
        else:
            await event.reply("```\n" + format_stats(rows, since, until, cfg, html=False) + "\n```")

    @bot.on(events.NewMessage(pattern=r"^/groupes\b"))
    async def _groupes(event):
        if not allowed(event):
            return
        ents = await resolve_chats(user_client, cfg, include_ignored=True)
        if not ents:
            await event.reply("Aucun groupe trouvé.")
            return
        await event.reply(
            "👆 Clique sur un groupe pour changer son statut "
            "(⬜ sélectif → 🟦 complet → 🟥 ignoré → ⬜…) :",
            buttons=group_buttons(ents, cfg))

    @bot.on(events.CallbackQuery(pattern=re.compile(rb"^grp:-?\d+$")))
    async def _grp_cb(event):
        oid = get_owner_id(cfg)
        if oid is None or event.sender_id != oid:
            await event.answer("⛔ Ce bot n'est pas pour toi.", alert=True)
            return
        chat_id = event.data.decode("utf-8")[4:]
        ents = await resolve_chats(user_client, cfg, include_ignored=True)
        ent = next((e for e in ents if str(e.id) == chat_id), None)
        name = (getattr(ent, "title", None) or chat_id) if ent else chat_id
        mode = group_mode(cfg, ent) if ent else "sélectif"
        new_mode = NEXT_MODE[mode]
        update_group_mode(cfg, chat_id, new_mode)
        await event.answer(f"{name} → {new_mode}")
        try:
            await event.edit(buttons=group_buttons(ents, cfg))
        except Exception:
            pass

    @bot.on(events.NewMessage(pattern=r"^/(historique|recaps|archives)\b"))
    async def _hist(event):
        if not allowed(event):
            return
        await send_archive_picker(bot, event, day=None)

    @bot.on(events.CallbackQuery(pattern=re.compile(rb"^arch:\d{4}-\d{2}-\d{2}_\d{4}$")))
    async def _arch_cb(event):
        await handle_archive_callback(bot, user_client, cfg, event)

    @bot.on(events.NewMessage(pattern=r"^/recap\b\s*(.*)$"))
    async def _recap(event):
        if not allowed(event):
            return
        now = datetime.now(timezone.utc)
        parsed = parse_recap_arg(event.pattern_match.group(1))
        if parsed is None:
            await event.reply("❌ Argument invalide.\n\n" + HELP_TEXT.format(at=cfg.recap_at))
            return
        if parsed[0] == "archive":
            await send_archived(bot, user_client, cfg, event, parsed[1], parsed[2])
            return
        parsed = expand_day_args(parsed, cfg, now)
        _, from_s, to_s, from_day, to_day = parsed
        reporter = Reporter(send=event.reply)  # un seul message édité dans le chat privé
        try:
            since, until, collected = await prepare_window(
                user_client, cfg, now, from_s, to_s, from_day, to_day, reporter=reporter)
        except ValueError as e:
            await reporter.finish()
            await event.reply(f"❌ {e} — exemple : /recap 08:00 18:30")
            return
        try:
            await ensure_bot_reachable(bot, cfg)
            await run_window(user_client, bot, cfg, since, until, collected,
                             reporter=reporter)
        except Exception as e:
            log.exception("Échec du récap")
            await reporter.finish()
            await event.reply(f"❌ Échec du récap : {e}")
        else:
            await reporter.finish()  # ne garde que le récap dans le chat


def next_recap_at(cfg: Config, now: datetime) -> datetime:
    """Prochaine occurrence de RECAP_AT (heure locale)."""
    tz = ZoneInfo(cfg.timezone)
    rt = parse_hhmm(cfg.recap_at)
    local = now.astimezone(tz)
    target = local.replace(hour=rt.hour, minute=rt.minute, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target


def already_sent_today(cfg: Config, since: datetime, now: datetime) -> bool:
    """Idempotence : le récap de cette plage a-t-il déjà été envoyé aujourd'hui ?"""
    last = load_state().get("last_run")
    if not last:
        return False
    last_dt = datetime.fromisoformat(last)
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    tz = ZoneInfo(cfg.timezone)
    return (last_dt >= since
            and last_dt.astimezone(tz).date() == now.astimezone(tz).date())


async def daily_loop(user_client, bot, cfg: Config):
    """Récap quotidien à RECAP_AT, DANS le process --listen (même session
    Telethon : ne jamais faire tourner un one-shot en parallèle du listener,
    le fichier .session SQLite est verrouillé)."""
    while True:
        target = next_recap_at(cfg, datetime.now(timezone.utc))
        now = datetime.now(timezone.utc)
        wait = (target.astimezone(timezone.utc) - now).total_seconds()
        log.info("Prochain récap quotidien : %s (dans %.0f min).",
                 target.strftime("%d/%m %H:%M"), wait / 60)
        await asyncio.sleep(max(wait, 1))
        try:
            now = datetime.now(timezone.utc)
            since, until, collected = await prepare_window(user_client, cfg, now)
            if already_sent_today(cfg, since, now):
                log.info("Récap déjà envoyé pour cette plage, on saute.")
                continue
            await run_window(user_client, bot, cfg, since, until, collected)
        except Exception:
            log.exception("Échec du récap quotidien (nouvel essai demain).")


async def do_login(cfg: Config):
    """Login interactif Telethon (téléphone + code) pour créer la session."""
    client = make_user_client(cfg)
    await client.start()
    me = await client.get_me()
    print(f"✅ Session créée pour @{me.username or me.first_name} (id {me.id})")
    print(f"   Fichier session : {cfg.session_file}")
    print(f"   → mets MY_USER_ID={me.id} dans .env")
    await client.disconnect()


async def main():
    parser = argparse.ArgumentParser(description="Récap Telegram via Mistral AI (bot privé)")
    parser.add_argument("--from", dest="from_s", default=None, metavar="HH:MM",
                        help="début de la fenêtre (défaut : ancre = ton dernier message avant 8h, fallback hier 18h30)")
    parser.add_argument("--to", dest="to_s", default=None, metavar="HH:MM",
                        help="fin de la fenêtre (défaut : maintenant ; si début > fin sans dates : début hier, fin aujourd'hui)")
    parser.add_argument("--from-date", dest="from_day_s", default=None, metavar="JJ/MM[/AAAA]",
                        help="date de début avec --from (ex. --from 09:00 --from-date 08/05)")
    parser.add_argument("--to-date", dest="to_day_s", default=None, metavar="JJ/MM[/AAAA]",
                        help="date de fin avec --to (ex. --to 18:30 --to-date 10/05)")
    parser.add_argument("--day", dest="day_s", default=None, metavar="JJ/MM[/AAAA]",
                        help="toute la journée de cette date : [JJ/MM 00:00 → JJ/MM+1 00:00[")
    parser.add_argument("--listen", action="store_true",
                        help="bot actif en chat privé (/recap, /recap 08:00 18:30)")
    parser.add_argument("--dry-run", action="store_true",
                        help="affiche le récap dans le terminal sans l'envoyer")
    parser.add_argument("--login", action="store_true",
                        help="login interactif Telethon (première connexion)")
    args = parser.parse_args()
    if (args.from_s is None) != (args.to_s is None):
        parser.error("--from et --to vont ensemble (ou utilise --day JJ/MM)")

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    cfg = Config()

    if args.login:
        await do_login(cfg)
        return

    if not cfg.session_file.exists():
        if sys.stdin.isatty():
            log.info("Pas de session Telethon (%s), login interactif…", cfg.session_file)
            await do_login(cfg)
        else:
            log.error("Session Telethon absente (%s). Lance d'abord : python recap.py --login",
                      cfg.session_file)
            sys.exit(2)

    user_client = make_user_client(cfg)
    bot = make_bot_client(cfg)

    if args.listen:
        if bot is None:
            log.error("--listen nécessite TG_BOT_TOKEN dans .env (bot créé via @BotFather).")
            sys.exit(2)
        register_bot_handlers(bot, user_client, cfg)
        await user_client.start()
        await start_bot(bot, cfg)
        try:
            await set_bot_commands(bot, cfg)
        except Exception as e:
            log.warning("setMyCommands a échoué (menu '/' non mis à jour) : %s", e)
        log.info("Bot actif en chat privé (Ctrl+C pour arrêter). Récap quotidien à %s "
                 "(géré dans ce process).", cfg.recap_at)
        asyncio.create_task(daily_loop(user_client, bot, cfg))
        await bot.run_until_disconnected()
        return

    async with user_client:
        if bot is not None:
            await start_bot(bot, cfg)
            await ensure_bot_reachable(bot, cfg)
        now = datetime.now(timezone.utc)
        reporter = Reporter()  # run planifié (one-shot) : progression en log seulement
        try:
            from_day = parse_date(args.from_day_s) if args.from_day_s else None
            to_day = parse_date(args.to_day_s) if args.to_day_s else None
            if args.day_s:
                w = expand_day_args(("day", parse_date(args.day_s)), cfg, now)
                args.from_s, args.to_s, from_day, to_day = w[1], w[2], w[3], w[4]
        except ValueError as e:
            log.error("%s — arrêt.", e)
            sys.exit(2)
        since, until, collected = await prepare_window(user_client, cfg, now,
                                                       args.from_s, args.to_s,
                                                       from_day, to_day,
                                                       reporter=reporter)

        # Idempotence du run par défaut : si le récap de cette plage a déjà été
        # envoyé aujourd'hui, on ne le renvoie pas (ex. timer relancé).
        if args.from_s is None and not args.dry_run and already_sent_today(cfg, since, now):
            log.info("Récap déjà envoyé pour cette plage (last_run=%s), rien à faire.",
                     load_state().get("last_run"))
            return
        await run_window(user_client, bot, cfg, since, until, collected,
                         dry_run=args.dry_run, reporter=reporter)
        if bot is not None:
            await bot.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except SystemExit:
        raise
    except Exception:
        # exit non-zéro : le timer systemd remonte l'échec (réseau down, etc.)
        log.exception("Échec irrécupérable")
        sys.exit(1)
