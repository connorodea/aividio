FROM python:3.13-slim

WORKDIR /workspace

RUN apt-get update && apt-get install -y \
    gcc \
    postgresql-client \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8080

CMD ["python", "-m", "uvicorn", "src.video_studio.main:app", "--host", "0.0.0.0", "--port", "8080"]
