# tg-recap — récap de tes groupes Telegram par Mistral AI, dans le chat privé d'un bot

Chaque jour à **18h30**, un récap de l'activité de tes groupes Telegram arrive dans le
**chat privé d'un bot** que tu as créé (le bot n'est **jamais** ajouté aux groupes).
**Fenêtre par défaut** : on fait l'extract complet de tous tes chats entre **hier 18h30**
et maintenant ; dans cet extract, tous **tes** messages sont repérés et l'ancre =
ton **dernier message avant 8h00** → le récap couvre [ancre → 18h30]. Si tu n'as rien
envoyé avant 8h00 (ou pas du tout), repli : **[hier 18h30 → 18h30]** (les groupes sont
actifs la nuit). Tes messages de la journée sont inclus dans tous les cas.
À la demande : `/recap 08:00 14:00` dans le chat du bot pour une plage précise.

Le récap est structuré par groupe, avec des **liens cliquables** vers les messages
d'origine (`https://t.me/c/<id>/<msg_id>`) et une ligne « À lire / répondre » par
groupe. Une copie Markdown est archivée dans `recaps/recap_<date>.md`.

**Lecture seule** : la lecture des groupes se fait avec ta propre session Telethon
(aucun bot dans les groupes, aucun service tiers). Le bot ne sert qu'à te livrer le
récap en privé et à recevoir tes commandes — il ne répond qu'à ton ID (`MY_USER_ID`).

## Architecture

```
Telegram ──(session Telethon, ton compte, LECTURE SEULE)──► recap.py ──► API Mistral
                                                                │
                                          bot Telegram (TG_BOT_TOKEN, chat privé)
                                                                ▼
                                              récap HTML à 18h30 + /recap sur demande
                                                                │
                                              + archive recaps/recap_<date>.md
```

- **Lecture** : Telethon avec ta session utilisateur (un bot Bot API ne peut pas
  lire l'historique des groupes — d'où la session perso, lecture seule).
- **Livraison / commandes** : un bot créé via @BotFather, en chat privé uniquement.
- **LLM** : API Mistral (`mistral-small-latest` par défaut, ~1–3 centimes/jour).

## Installation pas à pas

### 1. Clés Telegram (api_id / api_hash)

1. <https://my.telegram.org> → *API development tools* → crée une app.
2. Note `api_id` et `api_hash`.

### 2. Le bot de livraison (chat privé uniquement)

1. Sur Telegram, parle à **@BotFather** → `/newbot` → choisis un nom → copie le **token**.
2. Note ton propre ID : parle à **@userinfobot** → il te donne ton `ID`.
3. Dans `.env` : `TG_BOT_TOKEN=...` et `MY_USER_ID=...` (le bot ne répondra qu'à toi ;
   sans `MY_USER_ID`, le premier `/start` verrouille le bot sur cet utilisateur).

### 3. Clé API Mistral

<https://console.mistral.ai> → *API keys* → crée une clé → `MISTRAL_API_KEY`.

### 4. Installe le projet

```bash
cd "Appli récap Telegram"
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env
# édite .env : TG_API_ID, TG_API_HASH, TG_BOT_TOKEN, MY_USER_ID, MISTRAL_API_KEY

git init   # optionnel — .gitignore exclut .env, *.session, recaps/, state.json
```

### 5. Premier login Telethon (une seule fois, interactif)

```bash
.venv/bin/python recap.py --login
# entre ton numéro de téléphone, puis le code reçu sur Telegram
```

Crée `recap_session.session` (accès complet à ton compte : **ne le versionne jamais**,
il est dans `.gitignore`). Le login affiche aussi ton `MY_USER_ID`.

### 6. Configure tes groupes (dans `.env`)

```bash
RECAP_CHATS=            # liste blanche ; vide = tous les groupes/canaux actifs
RECAP_IGNORE_CHATS=     # ignorés complètement        ex. @groupe_bavard,-1009876543210
RECAP_FULL_CHATS=       # mode "complet" : TOUT est résumé (ex. ton asso)
```

Chaque entrée : `@username`, ID numérique (`-100...`), ou **titre exact** du groupe.
Les groupes non listés dans `RECAP_FULL_CHATS` sont en mode « sélectif » : seuls les
sujets utiles/intéressants ou nécessitant une réponse sont retenus.

### 7. Test sans envoi

```bash
.venv/bin/python recap.py --dry-run                          # fenêtre par défaut (ancre -> maintenant)
.venv/bin/python recap.py --from 08:00 --to 14:00 --dry-run   # aujourd'hui 08:00 -> 14:00
.venv/bin/python recap.py --from 22:00 --to 06:00 --dry-run   # fenêtre de nuit : hier 22h -> aujourd'hui 6h
.venv/bin/python recap.py --from 09:00 --to 18:30 --from-date 08/05 --to-date 10/05 --dry-run   # week-end complet
```

### 8. Bot en chat privé (commandes à la demande)

```bash
.venv/bin/python recap.py --listen
```

Puis dans le chat privé de ton bot (le menu **/** les liste avec leurs descriptions,
enregistrées automatiquement au démarrage du listener via `setMyCommands`) :

| Commande | Effet |
|---|---|
| `/recap` | fenêtre par défaut : extract d'hier 18h30 → maintenant, ancré sur ton dernier message avant 8h00 (repli : hier 18h30) |
| `/recap 16/05` | **toute la journée du 16/05** : [16/05 00:00 inclus → 17/05 00:00 exclus[ |
| `/recap 08:00 18:30` | aujourd'hui 08:00 → 18:30. **Si début > fin** : début *hier*, fin *aujourd'hui* (fenêtre de nuit, ex. `22:00 06:00` = cette nuit) |
| `/recap 08/05 09:00 18:30` | le 08/05 de 09:00 à 18:30 |
| `/recap 08/05 09:00 10/05 18:30` | du 08/05 09:00 au 10/05 18:30 — dates `JJ/MM` ou `JJ/MM/AAAA` (week-end, vacances…) |
| `/recap 08/05 10/05` | jours entiers : [08/05 00:00 → 11/05 00:00[ (fin exclue) |
| `/recap 10/05 18:30` | récap **archivé** du 10/05 à 18h30 (reconverti en HTML à la volée) |
| `/historique` (alias `/recaps`) | **sélecteur interactif** (boutons inline) des 25 derniers récaps archivés — clique pour recevoir |
| `/groupes` | **statut d'analyse de chaque groupe** : ⬜ sélectif → 🟦 complet → 🟥 ignoré (clic = cycle). Persisté dans `.env` (`RECAP_FULL_CHATS`/`RECAP_IGNORE_CHATS`), donc aussi pris en compte par le récap auto de 18h30 |
| `/stats [N\|JJ/MM\|JJ/MM JJ/MM\|HH:MM HH:MM]` | compte les messages à lire sur la période (défaut : 24h) : msgs/groupe, msgs/jour, caractères → estime la taille du prompt et le coût Mistral |
| `/start` / `/help` | aide |

Règles de dates : **jamais de futur** (max = aujourd'hui/maintenant) ; `JJ/MM` sans année =
année en cours, ou année précédente si la date serait dans le futur ; si deux dates sans
année sont incohérentes (`18/12 05/01` vu en décembre), c'est le **début** qui repasse à
l'année précédente. Toutes les fenêtres sont `[début inclus, fin exclus[`. En CLI :
`--day 16/05` = toute la journée, `--from/--to` + `--from-date/--to-date` pour le reste.

Pendant un `/recap`, le bot t'indique sa progression dans le chat privé :
`⏳ Étape 1/4 — récupération…` → `2/4 — analyse de l'extract…` → `3/4 — récap par l'IA…` → `4/4 — finalisation/envoi…`.

**Pipeline** : extract complet au lancement (script) → analyse de l'extract par script
(ancre = ton dernier message avant 8h00, fallback hier 18h30 ; filtres de groupes) →
l'IA (Mistral) ne fait que le récap, avec le mode de chaque groupe, et renvoie un
Markdown archivé tel quel (`recaps/recap_<date>.md`) → le script traite ce fichier
(conversion HTML Telegram, découpage < 4096 caractères) → le bot te l'envoie.

## Publication sur GitHub + image Docker automatique (GHCR)

Le déploiement TrueNAS tire l'image depuis GitHub : à chaque push sur `main`,
GitHub Actions build l'image et la pousse sur **GHCR** (`ghcr.io/<user>/<repo>:latest`)
— voir `.github/workflows/build-push.yml`. Aucun secret à configurer
(le `GITHUB_TOKEN` suffit, `permissions: packages: write` est dans le workflow ;
il faut juste autoriser Actions en écriture : *Settings → Actions → General →
Workflow permissions → Read and write*).

```bash
git init -b main && git add -A && git commit -m "tg-recap v1"
git remote add origin https://github.com/<ton-username>/<repo>.git
git push -u origin main          # déclenche le premier build (onglet Actions)
```

L'image ne contient **aucun secret** (`.dockerignore` exclut `.env`, `*.session`,
`recaps/`, `state.json`). Rend le package GHCR **public** (Settings du package
sur GitHub) pour que TrueNAS tire l'image sans credentials — ou configure un PAT
`read:packages`.

## Déploiement automatique à 18h30

### systemd (serveur Linux)

```bash
sudo cp deploy/tg-recap.service deploy/tg-recap.timer deploy/tg-recap-listener.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tg-recap-listener.service # bot /recap + récap auto 18h30 (dans le même process)
# OU (sans bot) : sudo systemctl enable --now tg-recap.timer
```

- ⚠️ **Ne jamais lancer le timer ET le listener en même temps** : même fichier
  `recap_session.session` (verrou SQLite). Le listener (`--listen`) fait **aussi**
  le récap quotidien à `RECAP_AT` (18h30) en interne — choisis l'un ou l'autre.
- Un échec sort en code non-zéro : `systemctl status tg-recap.service` / `journalctl -u tg-recap.service`.
- Après modification de `.env` : rien à faire pour le timer (`.env` relu à chaque run) ;
  `sudo systemctl restart tg-recap-listener.service` pour le listener.
- ⚠️ **Ne jamais lancer le timer ET le listener en même temps** : même fichier
  `recap_session.session` (SQLite verrouillé). Le listener (`--listen`) fait **aussi**
  le récap quotidien à `RECAP_AT` en interne — choisis l'un ou l'autre.

### TrueNAS SCALE (image GHCR depuis GitHub, mises à jour auto)

1. **Push le projet sur GitHub** (section ci-dessus) → image `ghcr.io/<user>/<repo>:latest`
   buildée automatiquement (onglet *Actions* sur GitHub pour suivre).
2. **Dataset** `apps/tg-recap/data` sur le NAS : mets-y ton `.env` rempli
   (`TG_API_ID`, `TG_API_HASH`, `TG_BOT_TOKEN`, `MY_USER_ID`, `MISTRAL_API_KEY`,
   `RECAP_*`) — le `.env` ne quitte jamais le NAS, il n'est pas dans l'image.
3. **Session Telethon** : `python recap.py --login` en local (ou sur le NAS :
   `docker run -it --rm --entrypoint /usr/local/bin/python -v /mnt/<pool>/apps/tg-recap/data:/data -e RECAP_DATA_DIR=/data ghcr.io/<user>/<repo>:latest recap.py --login`),
   puis copie `recap_session.session` dans le dataset `data/`.
4. **App** : Apps → *Custom App* → colle `docker-compose.yaml` en remplaçant
   `ghcr.io/<ton-username>/<nom-du-repo>:latest` et le chemin du volume
   (`/mnt/<pool>/apps/tg-recap/data:/data`). Variables : `RECAP_AT` (18:30),
   `LISTEN=1` (bot `/recap`), `TZ`.
5. **Déploie** → vérifie les logs (UI Apps ou Shell : `docker logs <conteneur>`).
6. **Mise à jour AUTO** : garde le tag `:latest` (ne jamais épingler de SHA).
   L'entrypoint vérifie toutes les `RECAP_UPDATE_CHECK_MIN` minutes (60 par défaut)
   le digest GHCR de `:latest` ; si un nouveau push GitHub a publié une image, le
   conteneur s'arrête et `restart: unless-stopped` recrée le pod avec la nouvelle
   image. Log typique : `Nouvelle image détectée (sha256:...) -> arrêt, recréation…`.
   (Sans bouton Update : éditer l'app et re-sauvegarder, ou `k3s ctr images pull`.)

## Test en réel (étape par étape)

1. **Telegram** : <https://my.telegram.org> → app → `TG_API_ID`/`TG_API_HASH` ;
   **@BotFather** → `/newbot` → `TG_BOT_TOKEN` ; **@userinfobot** → `MY_USER_ID`.
   Parle une première fois à ton bot (bouton *Start*) pour ouvrir le chat privé.
2. **Mistral** : <https://console.mistral.ai> → clé API → `MISTRAL_API_KEY`.
3. `.env` rempli (voir `.env.example`) ; `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`.
4. `python recap.py --login` → entre ton numéro puis le code SMS reçu sur Telegram.
5. `python recap.py --dry-run` → vérifie dans les logs : extract, ancre (dernier message
   avant 8h), groupes ignorés/absents, modèle choisi, stats.
6. `python recap.py` → le récap arrive dans le **chat privé du bot** (+ message de stats).
7. Teste le bot : `/start`, `/recap 08:00 12:00`, `/recap 16/05`, `/stats 7`, `/historique` (clique un bouton).
8. Déploie sur TrueNAS (section ci-dessus) → récap auto à 18h30 + `/recap` à la demande.

## Fichiers

```
recap.py            # script principal
requirements.txt    # telethon, mistralai
.env                # secrets (non versionné) — voir .env.example
recaps/             # archives Markdown horodatées (non versionnées)
state.json          # owner du bot + last_run (idempotence, non versionné)
recap_session.session / recap_bot.session   # sessions (NON versionnées !)
deploy/             # unités systemd (service, timer 18h30, listener bot)
Dockerfile          # image conteneur (buildée par CI sur GHCR)
docker-compose.yaml # app custom TrueNAS SCALE (image ghcr.io/<user>/<repo>:latest)
docker-entrypoint.sh# boucle : récap quotidien à RECAP_AT + bot /recap
.github/workflows/  # build + push auto de l'image à chaque push sur main
tests/              # fixture réaliste + test live hors ligne (51 checks)
```

## Format du récap

- **Mistral renvoie du Markdown** : c'est le format natif des LLM, le plus fiable à
  générer (moins de risques de balises cassées qu'en HTML direct).
- **Stockage serveur** : le Markdown brut est archivé tel quel dans
  `recaps/recap_<AAAA-MM-JJ>_<HHMM>.md` — format le plus adapté au stockage (compact,
  relisible, convertible). Retrouver un ancien récap : `/recap 10/05 18:30` dans le bot.
- **Envoi Telegram** : le script convertit le Markdown en **HTML Telegram**
  (`parse_mode="html"`, échappement HTML d'abord) : titres de groupes en gras, `*italique*`
  en italique, liens `[msg](...)` → liens cliquables natifs, messages découpés sous
  4096 caractères sans couper un lien. Dans l'historique de la conversation avec le bot,
  aucun Markdown brut n'apparaît : que du texte riche. Telegram n'a pas de vrais titres
  HTML : le nom du groupe est en gras.
- **Liens garantis valides** : après le récap IA, le script répare chaque lien
  (`fix_links`) pour qu'il pointe vers un (chat, message) réellement présent dans
  l'extract — mauvais chat corrigé, id inconnu → texte sans lien. Les liens sont
  construits depuis l'ID nu du canal (`t.me/c/<id>/<msg_id>`), jamais inventés.

## Comportement et garanties

- **Lecture seule** sur les groupes/canaux ; **les MP ne sont jamais lus** (seuls les
  groupes et canaux sont extraits). Dans les **groupes forum**, l'extract est fait
  **par topic** (`RECAP_MAX_TOPICS` max) : chaque sujet actif a sa propre section
  `Groupe › Sujet` dans le récap, avec le mode (complet/sélectif) du groupe.
- Livraison **uniquement** dans le chat privé du bot avec `MY_USER_ID` (repli : Saved Messages).
- Liens `https://t.me/c/<id_sans_-100>/<msg_id>` (supergroupes/canaux ; les groupes
  basiques n'ont pas de lien direct — le nom du groupe est alors affiché en clair).
- Fenêtre par défaut : **extract complet** de tous les chats entre hier `RECAP_AT`
  (18h30 la veille) et maintenant ; ancre = dernier message de l'utilisateur avant
  8h00 **dans cet extract** → fenêtre [ancre → fin] ; repli si aucun avant 8h00 :
  [hier 18h30 → fin]. L'extract est borné par `RECAP_MAX_MSGS`/`RECAP_MAX_CHARS` par chat.
- **Idempotence** : `state.json` mémorise le dernier envoi ; un run par défaut déjà
  couvert aujourd'hui n'est pas renvoyé (les plages explicites `--from/--to` si).
- Retry ×3 avec backoff (2s, 4s) sur l'API Mistral ; exit non-zéro en échec définitif.

## Limites de l'analyse

- **Par chat** : plafonds de sécurité `RECAP_MAX_MSGS` (défaut 100 000) et
  `RECAP_MAX_CHARS` (défaut 3 800 000 caractères) — assez hauts pour qu'aucun
  message ne soit perdu en pratique ; si un chat les dépasse, un warning est logué.
- **Au total** : le prompt envoyé à Mistral = la **somme de tous les chats**. Contextes
  (déc. 2026) : `mistral-small-latest` ~256k tokens, `mistral-medium-latest` ~256k,
  `mistral-large-latest` ~1M tokens (~4M caractères). Au-delà du contexte du modèle : découper.
- **Estimation** : `/stats 7` (ou `/stats 08/05 10/05`) compte les messages et caractères
  réellement lus sur la période → tokens ≈ caractères / 4.
- **Choix du modèle (auto)** : à chaque récap, la taille de l'extract est estimée
  (~4 caractères/token) : si elle est sous `MISTRAL_BIG_THRESHOLD_TOKENS` (défaut 40000,
  au-delà le petit modèle liste au lieu de résumer) et rentre dans `MISTRAL_CTX_DEFAULT`,
  on prend `MISTRAL_MODEL` ; sinon `MISTRAL_MODEL_BIG` si ça rentre
  dans `MISTRAL_CTX_BIG` (1M tokens) ; sinon **résumé en plusieurs passes
  (map-reduce)** : l'extrait est découpé en morceaux qui rentrent dans le
  contexte, chaque morceau est résumé, puis les partiels sont fusionnés —
  aucun message n'est tronqué.
- **Stats de chaque récap** : envoyées à la fin (message séparé) et en footer de
  l'archive `.md` : nb de messages lus, nb de mots, **temps de lecture normale estimé**
  (~200 mots/min), fenêtre, modèle retenu et tokens estimés.
- **Lecture Telegram** : aucun souci pour viser le passé (vacances…) grâce à
  `offset_date` ; la seule limite est le nombre de messages parcourus (paginé par 100),
  donc un peu plus long, c'est tout.

| Plage demandée | Faisable en une passe ? |
|---|---|
| 1 jour | ✅ oui — aucune troncature (caps par défaut très hauts) |
| 1 semaine | ✅ oui — passe directe si < 1M tokens, sinon multi-passes auto |
| 1 mois | ✅ oui — multi-passes auto (map-reduce), coût/latence en hausse |
| 1 an | ⚠️ faisable en multi-passes mais très lourd — préférer des récap par semaine/mois |

## Coût

Vérifie l'usage sur <https://console.mistral.ai> (*Usage*). `RECAP_MAX_MSGS` /
`RECAP_MAX_CHARS` bornent la taille du prompt envoyée à Mistral.

## Tests (hors ligne, sans compte Telegram)

```bash
python3 tests/make_fixture.py     # génère tests/fixture_extract.json (~11 chats, ~1900 messages :
                                 # supergroups, canal, groupe basique, DM, photos/gifs/vidéos/stickers/
                                 # sondages/service/longs messages/mentions + messages perso)
python3 tests/run_live_test.py    # branche de faux clients Telethon/Mistral sur le vrai recap.py
                                 # et vérifie toute la pipeline (51 checks : ancre, prompt, modes de
                                 # groupes, livraison HTML en chunks ≤ 4096, archive, stats, /historique…)
```

## Dépannage

| Symptôme | Cause / solution |
|---|---|
| Le bot ne répond pas | `MY_USER_ID` faux ou bot pas verrouillé → envoie `/start` ; vérifie `TG_BOT_TOKEN` |
| `Session Telethon absente` | Lancer `python recap.py --login` depuis un terminal |
| `Variables manquantes : ...` | `.env` incomplet — voir `.env.example` |
| Fenêtre vide | Peu d'activité, groupe dans `RECAP_IGNORE_CHATS`, ou ancre = 8h00 (rien envoyé avant 8h) |
| Liens invalides | Normal pour les groupes basiques (non supergroup) |
| Timer non déclenché | `systemctl list-timers` ; `journalctl -u tg-recap.service` |
