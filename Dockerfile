FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV DRIVE_FOLDER_URL="https://drive.google.com/drive/folders/1C-SXbNAw43ydZ67Dn8t6RJRtFzL9GX3K?usp=drive_link"

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-pip \
    fdroidserver \
    android-sdk-build-tools \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN AAPT2_BIN=$(find /usr/lib/android-sdk/build-tools -name "aapt2" | head -n 1) \
    && ln -sf "$AAPT2_BIN" /usr/local/bin/aapt2

WORKDIR /app
COPY requirements.txt .
RUN pip3 install --no-cache-dir --break-system-packages -r requirements.txt

COPY app.py .

EXPOSE 10000
CMD ["python3", "app.py"]
