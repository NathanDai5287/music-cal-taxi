FROM python:3.12-slim
RUN pip install --no-cache-dir aiohttp==3.10.10 mutagen==1.47.0 \
 && useradd -u 1000 -m importer && mkdir /buffer && chown importer /buffer
WORKDIR /app
COPY organize.py library.py app.py ./
COPY static ./static
USER importer
ENV PYTHONUNBUFFERED=1
EXPOSE 4534
CMD ["python", "app.py"]
