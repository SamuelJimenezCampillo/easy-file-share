FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY app.py /app/app.py
COPY static /app/static

RUN chmod -R a+rX /app

EXPOSE 8080
CMD ["python3", "/app/app.py"]
