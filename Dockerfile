FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

EXPOSE 8000

# Single worker: the deterministic path is CPU-bound and short. Scale with
# replicas rather than in-process workers.
#
# `exec` makes uvicorn the container's first process, so the stop signal a
# deploy sends reaches it. Started through the shell alone, the shell took the
# signal and passed nothing on; the server was killed outright, and jobs it was
# running were never handed back to the queue -- they waited ten minutes for
# another server and spent one of their two tries. The graceful-shutdown limit
# leaves time inside the host's ten-second stop to hand them back.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --timeout-graceful-shutdown 5"]
