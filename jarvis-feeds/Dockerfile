ARG BUILD_FROM=ghcr.io/home-assistant/amd64-base-python:3.12-alpine3.18
FROM $BUILD_FROM

# ffmpeg rotates the crate-cam still; tzdata gives zoneinfo a real
# America/Chicago zone (Alpine ships no tz database).
RUN apk add --no-cache ffmpeg tzdata

WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app/ /app/
COPY run.sh /
RUN chmod a+x /run.sh

CMD ["/run.sh"]
