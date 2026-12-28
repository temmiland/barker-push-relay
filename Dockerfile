FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
# pip is only needed for this step. Removing it, and the copy bundled with Python, keeps
# its advisories out of the image.
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt \
    && pip uninstall --yes --root-user-action=ignore pip \
    && rm -r /usr/local/lib/python3.*/ensurepip
COPY src/ .
RUN groupadd --gid 10001 relay \
    && useradd --uid 10001 --gid relay --no-create-home relay \
    && install -d -o relay -g relay -m 0700 /data

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    DB_PATH=/data/push.db
USER relay
EXPOSE 8080
CMD ["python", "-m", "relay"]
