FROM python:3.12-slim
# The alerts socket directory is created owned by hb-alerts (10002), so the
# shared hbui-alerts-sock volume gets that ownership whichever container
# starts first and mounts it.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin hbui  && mkdir -p /run/hbui-alerts  && chown 10002:10002 /run/hbui-alerts
WORKDIR /app
COPY web/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared/hbversions.py web/app.py ./
COPY web/templates templates
COPY web/static static
USER 10001
EXPOSE 8080
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "8", "--timeout", "330", "--worker-tmp-dir", "/tmp", "app:app"]
