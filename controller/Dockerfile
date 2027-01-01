FROM python:3.15.3-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY *.py ./
# healthy once the Kiwix library file exists, which the reader needs at start
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=10 \
  CMD python -c "import os,sys; sys.exit(0 if os.path.exists(os.environ.get('DOWNLOADS_DIR','/downloads') + '/library.xml') else 1)"
CMD ["python", "app.py"]
