# Verifier image for verify.py. Built locally by migrate-local.sh; it runs on
# an --internal Docker network, so dependencies are baked in at build time.
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
RUN pip install --no-cache-dir "psycopg[binary]==3.3.6"
COPY verify.py /verify.py
ENTRYPOINT ["python3", "-I", "/verify.py"]
