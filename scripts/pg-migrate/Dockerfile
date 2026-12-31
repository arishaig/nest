# Verifier image for verify.py. Built locally by migrate-local.sh; it runs on
# an --internal Docker network, so dependencies are baked in at build time.
FROM python:3.14-slim@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0
RUN pip install --no-cache-dir "psycopg[binary]==3.3.6"
COPY verify.py /verify.py
ENTRYPOINT ["python3", "-I", "/verify.py"]
