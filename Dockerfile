FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./

# UID 568 is the default "apps" user on TrueNAS, so a dataset owned by apps
# is writable without extra fiddling.
RUN useradd --uid 568 --no-create-home --shell /usr/sbin/nologin app \
    && mkdir /data && chown app /data
USER app

VOLUME /data

# Healthy = a check cycle finished recently (see healthcheck.py).
HEALTHCHECK --interval=60s --timeout=5s --start-period=120s --retries=3 \
    CMD ["python", "healthcheck.py"]

CMD ["python", "bot.py"]
