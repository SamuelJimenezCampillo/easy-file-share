# Nombre de la imagen base una sola vez: se usa en el FROM y en la etiqueta que
# deja escrito sobre qué está construida.
ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}
ARG BASE_IMAGE

# Versión que anuncia la imagen (etiqueta OCI de abajo). La pasa el workflow
# desde el tag (v1.2.0 → 1.2.0); al construir a mano se puede pisar:
#   docker build --build-arg VERSION=1.2.0 -t easy-file-share .
ARG VERSION=dev
ARG BUILD_DATE=dev
ARG VCS_REF=dev

# Etiquetas OCI estándar: son las que leen Watchtower, Diun, Portainer,
# Docker Desktop o docker-controller-bot para saber qué versión hay delante.
LABEL org.opencontainers.image.title="Easy file share" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.source="https://github.com/SamuelJimenezCampillo/easy-file-share" \
      org.opencontainers.image.url="https://github.com/SamuelJimenezCampillo/easy-file-share" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.description="Buzón web autenticado para subir y descargar archivos" \
      org.opencontainers.image.documentation="https://github.com/SamuelJimenezCampillo/easy-file-share#readme" \
      org.opencontainers.image.authors="Samuel Jiménez" \
      org.opencontainers.image.base.name="${BASE_IMAGE}"

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY app.py /app/app.py
COPY static /app/static
COPY LICENSE /app/LICENSE

# no root dentro del contenedor (en compose se puede sobreescribir con user:)
RUN useradd -r -u 10001 -M -s /usr/sbin/nologin appuser \
 && chmod -R a+rX /app
USER 10001:10001

EXPOSE 8080
CMD ["python3", "/app/app.py"]
