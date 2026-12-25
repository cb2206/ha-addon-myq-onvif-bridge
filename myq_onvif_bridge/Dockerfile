FROM bluenviron/mediamtx:1.23.0@sha256:f4834aaaae8fc4ddd120c19e2355d970a3d261202a9050c4fa69e56c55ef8b4a AS mediamtx

FROM python:3.13-alpine

RUN apk add --no-cache ffmpeg iproute2 iputils-arping \
    && pip install --no-cache-dir aiohttp==3.14.5 \
    && adduser -S -D -H -u 1000 bridge

COPY --from=mediamtx /mediamtx /usr/local/bin/mediamtx
COPY bridge /app/bridge

WORKDIR /app
CMD ["python3", "-u", "-m", "bridge"]
