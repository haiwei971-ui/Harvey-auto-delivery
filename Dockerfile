FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
WORKDIR /srv
COPY requirements.txt ./
RUN pip install --only-binary=:all: --no-cache-dir --disable-pip-version-check -r requirements.txt \
    && groupadd --gid 10001 harvey \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /srv harvey \
    && install -d -m 0700 -o harvey -g harvey /data
COPY app/ app/
COPY web/ web/
COPY LICENSE ./
RUN chmod -R a+rX /srv/app /srv/web /srv/LICENSE
USER harvey
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=8s --start-period=45s --retries=3 \
    CMD ["python","-c","import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=6).close()"]
CMD ["uvicorn","app.edge:portal","--factory","--host","0.0.0.0","--port","8000","--no-access-log"]
