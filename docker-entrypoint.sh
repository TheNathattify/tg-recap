#!/bin/sh
# Entrypoint du conteneur tg-recap (TrueNAS SCALE / docker compose).
#
# - LISTEN=1 (défaut) : un seul process `recap.py --listen` (bot /recap + récap auto RECAP_AT).
# - LISTEN=0 : boucle de one-shots quotidiens à RECAP_AT.
# - AUTO-UPDATE : toutes les RECAP_UPDATE_CHECK_MIN minutes, le digest GHCR de
#   l'image :latest est comparé à celui enregistré dans /data/.image_digest ;
#   si une nouvelle image est publiée (nouveau push GitHub -> CI), le conteneur
#   s'arrête (exit 0) et `restart: unless-stopped` recrée le pod, qui pull la
#   nouvelle image (tag :latest => pull policy Always). Ne JAMAIS épingler un SHA.
set -e
cd /app

IMAGE_REPO="thenathattify/tg-recap"
DIGEST_FILE=/data/.image_digest
CHECK_MIN="${RECAP_UPDATE_CHECK_MIN:-60}"

remote_digest() {
    python - "$IMAGE_REPO" <<'PYEOF'
import json, sys, urllib.request
repo = sys.argv[1]
try:
    tok = json.load(urllib.request.urlopen(
        f"https://ghcr.io/token?scope=repository:{repo}:pull", timeout=15))["token"]
    req = urllib.request.Request(
        f"https://ghcr.io/v2/{repo}/manifests/latest",
        headers={"Authorization": f"Bearer {tok}",
                 "Accept": "application/vnd.oci.image.index.v1+json,"
                           "application/vnd.docker.distribution.manifest.list.v2+json,"
                           "application/vnd.docker.distribution.manifest.v2+json,"
                           "application/vnd.oci.image.manifest.v1+json"})
    r = urllib.request.urlopen(req, timeout=15)
    print(r.headers.get("Docker-Content-Digest", ""))
except Exception as e:
    print(f"digest KO: {e}", file=sys.stderr)
PYEOF
}

# enregistre le digest courant au démarrage (sinon le watcher croirait à une update)
d0=$(remote_digest || true)
if [ -n "$d0" ]; then
    echo "$d0" > "$DIGEST_FILE" 2>/dev/null || true
fi

# --- l'app tourne en arrière-plan ---
if [ "${LISTEN:-1}" = "1" ]; then
    python recap.py --listen &
    APP_PID=$!
else
    RECAP_AT="${RECAP_AT:-18:30}"
    (
        while true; do
            now=$(date +%s)
            target=$(date -d "$RECAP_AT" +%s)
            if [ "$target" -le "$now" ]; then
                target=$(date -d "tomorrow $RECAP_AT" +%s)
            fi
            echo "Prochain récap : $(date -d "@$target" '+%Y-%m-%d %H:%M:%S %Z')"
            sleep $((target - now))
            echo "Lancement du récap quotidien…"
            python recap.py || echo "Échec du récap (voir logs) — nouvel essai demain."
        done
    ) &
    APP_PID=$!
fi

# --- watcher d'auto-update au premier plan (PID 1) ---
echo "Auto-update : digest GHCR vérifié toutes les ${CHECK_MIN} min (image :latest)."
while true; do
    sleep $((CHECK_MIN * 60))
    d=$(remote_digest || true)
    if [ -n "$d" ] && [ -f "$DIGEST_FILE" ] && [ "$d" != "$(cat "$DIGEST_FILE")" ]; then
        echo "$d" > "$DIGEST_FILE"
        echo "Nouvelle image détectée ($d) -> arrêt, recréation du pod avec la nouvelle image."
        kill "$APP_PID" 2>/dev/null || true
        exit 0
    fi
done
