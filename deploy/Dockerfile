# See compose.yml for how to run it.
FROM python:3.14-slim-trixie

# Bedrock needs curl's library. JAVA=1 adds Java, for Paper, Fabric and the other Java servers.
ARG JAVA=0
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl $([ "$JAVA" = 1 ] && echo openjdk-25-jre-headless) \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1000 --home-dir /data --create-home kellex

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py *.html LICENSE.txt ./
COPY assets assets

ENV HOME=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 KSM_REQUIRE_SIGN_IN=1
VOLUME /data
USER kellex
HEALTHCHECK --start-period=30s CMD curl -fsS -o /dev/null http://127.0.0.1:8765/login
CMD ["python", "browser_gui.py", "--no-browser", "--resume"]
