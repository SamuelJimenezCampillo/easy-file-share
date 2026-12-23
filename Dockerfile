FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY app.py /app/app.py
COPY static /app/static

# no root dentro del contenedor (en compose se puede sobreescribir con user:)
RUN useradd -r -u 10001 -M -s /usr/sbin/nologin appuser \
 && chmod -R a+rX /app
USER 10001:10001

EXPOSE 8080
CMD ["python3", "/app/app.py"]
