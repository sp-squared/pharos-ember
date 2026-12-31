FROM python:3.15.3-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
COPY sources.txt /config/sources.txt
COPY entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh && useradd --uid 1000 --create-home alexandria \
 && mkdir -p /data && chown alexandria /data
# entrypoint.sh fixes the data folder's owner, then drops to PUID/PGID (1000)
ENTRYPOINT ["/entrypoint.sh"]
EXPOSE 9090
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=5 \
  CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:9090/health', timeout=4); sys.exit(0)"
CMD ["python", "app.py"]
