FROM python:3.12-slim
RUN pip install --no-cache-dir \
      aiohttp==3.10.10 mutagen==1.47.0 \
      beautifulsoup4==4.12.3 lxml==5.2.1 \
 && useradd -u 1000 -m importer && mkdir /buffer && chown importer /buffer
WORKDIR /app
COPY organize.py library.py app.py ./
COPY url_import ./url_import
COPY static ./static
USER importer
ENV PYTHONUNBUFFERED=1
EXPOSE 4534
CMD ["python", "app.py"]
