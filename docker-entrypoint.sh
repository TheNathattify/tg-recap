#!/bin/sh
# Entrypoint du conteneur tg-recap (TrueNAS SCALE / docker compose).
# - LISTEN=1 (défaut) : un seul process `recap.py --listen` qui fait le bot
#   /recap EN PRATIQUE + le récap quotidien à RECAP_AT (même session Telethon :
#   ne jamais lancer un one-shot en parallèle, le .session est verrouillé).
# - LISTEN=0 : boucle de one-shots quotidiens à RECAP_AT.
# - RECAP_AT : heure du récap quotidien (défaut 18:30, TZ du conteneur)
set -e
cd /app

if [ "${LISTEN:-1}" = "1" ]; then
    exec python recap.py --listen
fi

RECAP_AT="${RECAP_AT:-18:30}"
while true; do
    now=$(date +%s)
    target=$(date -d "$RECAP_AT" +%s)
    if [ "$target" -le "$now" ]; then
        target=$(date -d "tomorrow $RECAP_AT" +%s)
    fi
    echo "Prochain récap : $(date -d "@$target" '+%Y-%m-%d %H:%M:%S %Z')"
    sleep $((target - now))
    echo "Lancement du récap quotidien…"
    python recap.py || echo "Échec du récap (voir logs ci-dessus) — nouvel essai demain."
done
