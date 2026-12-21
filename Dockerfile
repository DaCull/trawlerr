FROM python:3.13-slim

# musefs (static build from the DaCull/musefs fork release), for the musefs library backend.
ARG MUSEFS_VERSION=1.3.1-dacull.1
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git \
 && cd /tmp \
 && base="https://github.com/DaCull/musefs/releases/download/fork/v${MUSEFS_VERSION}" \
 && file="musefs-${MUSEFS_VERSION}-x86_64-unknown-linux-musl.tar.gz" \
 && curl -fsSLO "$base/$file" && curl -fsSLO "$base/$file.sha256" \
 && sha256sum -c "$file.sha256" \
 && mkdir m && tar -xzf "$file" -C m \
 && install -m 0755 "$(find m -type f -name musefs | head -1)" /usr/local/bin/musefs \
 && rm -rf /tmp/* \
 && musefs --version

WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[musefs]" \
 && apt-get purge -y git && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* /src

ENV TRAWLERR_CONFIG=/config/trawlerr.toml PYTHONUNBUFFERED=1
VOLUME ["/config"]
EXPOSE 7979
HEALTHCHECK --interval=60s --timeout=5s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:7979/api/v1/health', timeout=4)"
# time-zone data, so TZ (e.g. TZ=America/Phoenix in compose) sets the local time used in output
RUN [ -d /usr/share/zoneinfo/America ] || (apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*)
# runs as an ordinary user; give the /config volume to UID 1000 (or set user: in compose)
USER 1000:1000
ENTRYPOINT ["trawlerr"]
CMD ["serve"]
