FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY boundaries.py indexer.py search.py server.py ./
COPY static/ ./static/

ENV PYTHONUNBUFFERED=1

VOLUME /data/pmtiles
VOLUME /data/index

EXPOSE 8080

CMD ["python", "server.py"]
