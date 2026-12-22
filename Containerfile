FROM docker.io/library/python:3.12-slim-trixie AS base

USER root

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      mkvtoolnix \
      ca-certificates \
      curl \
      findutils \
      procps \
      tar \
      gzip && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY app/requirements.txt /app/requirements.txt

RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app/*.py /app/
COPY app/api /app/api
COPY app/services /app/services
COPY app/static /app/static
RUN mkdir -p /app/data && chown 1000:1000 /app/data

FROM base AS test
ENV MIN_FREE_MEDIA_SPACE_GB=0
COPY app/requirements-test.txt /app/
RUN pip install --no-cache-dir -r requirements-test.txt
COPY app/tests /app/tests
COPY app/pytest.ini /app/
USER 1000:1000
CMD ["python", "-m", "pytest", "-p", "no:cacheprovider", "-q"]

FROM base AS runtime
USER 1000:1000

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
