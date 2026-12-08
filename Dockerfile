FROM python:3.12-slim

# ffprobe is only needed for the "ffprobe"/"auto" metadata source
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/keeparr
COPY app ./app

ENV KEEPARR_CONFIG=/config \
    KEEPARR_PORT=4949 \
    PYTHONUNBUFFERED=1

VOLUME /config
EXPOSE 4949
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:%s/api/status'%os.environ['KEEPARR_PORT'])" || exit 1

CMD ["python", "-m", "app.main"]
