FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY recap.py docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh

# Toutes les données sensibles vivent dans /data (volume persistant) :
# .env, recap_session.session, state.json, recaps/
ENV RECAP_DATA_DIR=/data
VOLUME /data

ENTRYPOINT ["./docker-entrypoint.sh"]
