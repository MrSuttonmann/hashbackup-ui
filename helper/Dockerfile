FROM python:3.12-slim
# The hb binary isn't baked in: it's bind-mounted read-only from the host,
# so the UI always uses the same HashBackup build as your cron jobs.
COPY helper/hbhelper.py /app/hbhelper.py
ENV PYTHONUNBUFFERED=1
CMD ["python3", "/app/hbhelper.py"]
