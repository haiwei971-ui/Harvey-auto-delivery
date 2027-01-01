FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
WORKDIR /srv
COPY requirements.txt ./
RUN pip install --only-binary=:all: --no-cache-dir --disable-pip-version-check -r requirements.txt \
    && groupadd --gid 10001 harvey \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /srv harvey \
    && install -d -m 0700 -o harvey -g harvey /data
COPY app/ app/
COPY web/ web/
COPY LICENSE deploy/healthcheck.sh ./
# Cache imports once in the image. Runtime filesystems stay read-only.
RUN python -E -c "import app.edge, app.worker, uvicorn.protocols.http.h11_impl" && chmod -R a+rX /srv/app /srv/web /srv/LICENSE /srv/healthcheck.sh /srv/requirements.txt
USER harvey
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=8s --start-period=300s --start-interval=10s --retries=3 \
    CMD ["/bin/bash","--noprofile","--norc","-p","/srv/healthcheck.sh"]
CMD ["uvicorn","app.edge:portal","--factory","--host","0.0.0.0","--port","8000","--no-access-log"]
