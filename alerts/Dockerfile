FROM python:3.12-slim
# The data and socket directories are created owned by hb-alerts so the fresh
# named volumes mounted over them inherit that ownership.
RUN useradd --uid 10002 --no-create-home --shell /usr/sbin/nologin hbalerts \
 && mkdir -p /data /run/hbui-alerts \
 && chown 10002:10002 /data /run/hbui-alerts
WORKDIR /app
COPY alerts/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared/hbversions.py ./
COPY alerts/hbalerts/ hbalerts/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10002
EXPOSE 8081
CMD ["python", "-m", "hbalerts"]
