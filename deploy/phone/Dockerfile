# The phone agent on LiveKit Cloud's agent hosting, off his Mac: the audio no
# longer crosses a home Wi-Fi uplink (12 Oct: "se mai aude laguit").
# Built from a copy of this repo by scripts/deploy_phone.sh; the API on Render
# keeps its own Dockerfile at the root.
FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY app ./app
RUN python -m app.channels.phone.agent download-files
CMD ["python", "-m", "app.channels.phone.agent", "start"]
