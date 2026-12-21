FROM python:3.13-slim-bookworm
RUN pip install --no-cache-dir --only-binary=:all: "numpy>=2.1,<3" "opencv-python-headless>=4.10,<5" "av>=14,<17" "paho-mqtt>=2.1,<3"
LABEL io.hass.version="1.0.4" io.hass.type="app" io.hass.arch="aarch64|amd64"
WORKDIR /app
COPY calibration.json tracker.py main.py ./
CMD ["python", "-u", "main.py"]
