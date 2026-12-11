FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV PYTHONUNBUFFERED=1 \
    PORT=10000 \
    POWERCUT_STATE_PATH=/data/powercut_state.json

#CMD ["python", "main.py"]
CMD ["sh", "-c", "pip install --no-cache-dir -U yt-dlp; exec python main.py"]
