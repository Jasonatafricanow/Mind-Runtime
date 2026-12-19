FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MR_HTTP_HOST=0.0.0.0 \
    MR_HTTP_PORT=8881 \
    MR_STORAGE_ROOT=/data/mind-runtime \
    MR_HTTP_REQUIRE_ADMIN_TOKEN=1 \
    MR_MEM_API_MODE=truespan_v41 \
    MR_MEM_TRUESPAN_DECISION_MODE=off \
    MR_TRUESPAN_INSPIRATION_ENABLED=1 \
    MR_TRUESPAN_INSPIRATION_TICK_REFRESH_MODE=queue_only

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 mindruntime && useradd --uid 10001 --gid mindruntime --create-home mindruntime

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN python -m pip install --no-cache-dir . && python -m pip check \
    && mkdir -p /data/mind-runtime && chown mindruntime:mindruntime /data/mind-runtime

USER mindruntime
EXPOSE 8881
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8881/health', timeout=3).close()"
ENTRYPOINT ["mind-runtime-server"]
