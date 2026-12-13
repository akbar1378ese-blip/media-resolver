FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# always pull the newest extractors at build time
RUN pip install --no-cache-dir -U yt-dlp

COPY app.py .

ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "app.py"]
