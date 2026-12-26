FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HUYOU_DATA_DIR=/data
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl poppler-utils antiword && rm -rf /var/lib/apt/lists/* \
    && useradd -r -u 10001 -s /usr/sbin/nologin operator && install -d -m 0700 -o operator /data
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY run.py LICENSE ./
COPY school/*.html school/*.py ./school/
COPY huyou-login/*.py ./huyou-login/
COPY credit/*.py ./credit/
USER operator
EXPOSE 8765
ENTRYPOINT ["python", "run.py", "--host", "0.0.0.0", "--port", "8765"]
