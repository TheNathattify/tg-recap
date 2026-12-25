FROM python:3.11-slim

# Conteneur non-root (uid 1000). Le volume /data doit être writable par cet uid
# (sur l'hôte : chown -R 1000:1000 <dir-data>, ou override `user:` dans compose).
RUN groupadd -r -g 1000 recap && useradd -r -u 1000 -g recap recap

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY recap.py docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh && chown -R recap:recap /app

USER recap

# Toutes les données sensibles vivent dans /data (volume persistant) :
# .env, recap_session.session, state.json, recaps/
ENV RECAP_DATA_DIR=/data
VOLUME /data

# Arrêt propre de Telethon (SIGINT) au stop du conteneur
STOPSIGNAL SIGINT

ENTRYPOINT ["./docker-entrypoint.sh"]
