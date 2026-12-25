FROM python:3.13-slim

# tzdata — чтобы TZ работал (время в логах и сообщениях), ca-certificates — для https
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

# Claude Code CLI — разбор новостей по подписке (`claude -p` с CLAUDE_CODE_OAUTH_TOKEN из `claude setup-token`)
RUN curl -fsSL https://claude.ai/install.sh | bash
ENV PATH="/root/.local/bin:${PATH}" \
    DISABLE_AUTOUPDATER=1

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    POLYAGENT_DATA_DIR=/data \
    MARKET_HOST=0.0.0.0 \
    TZ=Europe/Oslo

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY run.py .
COPY polyagent ./polyagent
# статистика сетапов на истории (pa setups) — в DATA_DIR при первом старте, если там её нет
COPY data/setup_stats.json ./seed/setup_stats.json

# базы, кэш свечей и лог живут на томе, иначе слетят при редеплое
RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8096

CMD ["python", "run.py", "market", "--with-news"]
