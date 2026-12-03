# Verifier image for verify.py. Built locally by migrate-local.sh; it runs on
# an --internal Docker network, so dependencies are baked in at build time.
FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604
RUN pip install --no-cache-dir "psycopg[binary]==3.3.6"
COPY verify.py /verify.py
ENTRYPOINT ["python3", "-I", "/verify.py"]
