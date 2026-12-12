# Proveedor de PO tokens (Rust) y Deno, con checksums fijados.
# El plugin de yt-dlp es el 0.8.1 del mismo release: el paquete PyPI 2.x habla con el servidor Node.
FROM python:3.13-slim-bookworm AS tools

ARG DENO_VERSION=2.9.9
ARG DENO_SHA256=96d071a7efe3104f3aab665ea4cfd7be8268a9b0e1ecdb4648b0108da91dd909
ARG BGUTIL_VERSION=0.8.1
ARG BGUTIL_SHA256=e7c264a574fa2705b6e5dc62283a8a4e80130f27b9d7e9df44e6b09aa6151a87
ARG BGUTIL_PLUGIN_SHA256=99fd83b98fa93b193d6a3b69dc74410d76e7a2b889868c54d16121cac9060344

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl unzip \
    && curl -fsSL -o /tmp/deno.zip "https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/deno-x86_64-unknown-linux-gnu.zip" \
    && echo "${DENO_SHA256}  /tmp/deno.zip" | sha256sum -c - \
    && unzip -q /tmp/deno.zip -d /opt/deno \
    && curl -fsSL -o /opt/bgutil-pot "https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/download/v${BGUTIL_VERSION}/bgutil-pot-linux-x86_64" \
    && echo "${BGUTIL_SHA256}  /opt/bgutil-pot" | sha256sum -c - \
    && curl -fsSL -o /tmp/plugin.zip "https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/download/v${BGUTIL_VERSION}/bgutil-ytdlp-pot-provider-rs.zip" \
    && echo "${BGUTIL_PLUGIN_SHA256}  /tmp/plugin.zip" | sha256sum -c - \
    && mkdir -p /opt/yt-dlp-plugins/bgutil \
    && unzip -q /tmp/plugin.zip -d /opt/yt-dlp-plugins/bgutil \
    && chmod 755 /opt/bgutil-pot /opt/deno/deno \
    && rm -rf /var/lib/apt/lists/* /tmp/deno.zip /tmp/plugin.zip

FROM python:3.13-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libopus0 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 sesame

COPY --from=tools /opt/deno/deno /usr/local/bin/deno
COPY --from=tools /opt/bgutil-pot /usr/local/libexec/bgutil-pot
COPY --from=tools /opt/yt-dlp-plugins/bgutil /opt/yt-dlp-plugins/bgutil

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade -r requirements.txt \
    && mkdir -p /home/sesame/.config/yt-dlp/plugins \
    && cp -a /opt/yt-dlp-plugins/bgutil /home/sesame/.config/yt-dlp/plugins/bgutil \
    && chown -R sesame:sesame /home/sesame \
    && chmod 755 /usr/local/bin/deno /usr/local/libexec/bgutil-pot

COPY bot.py entrypoint.py ./
COPY sesame/ sesame/

ARG SESAME_VERSION=dev
ENV SESAME_VERSION=${SESAME_VERSION} \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LOG_LEVEL=INFO \
    HOME=/home/sesame \
    BGUTIL_BIN=/usr/local/libexec/bgutil-pot

# Sin privilegios de root y sin puertos publicados: el proveedor solo escucha en 127.0.0.1.
USER sesame
ENTRYPOINT ["python", "-O", "entrypoint.py"]
CMD ["bot"]
