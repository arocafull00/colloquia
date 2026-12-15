FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    XDG_CONFIG_HOME=/opt/colloquia-config \
    COLLOQUIA_ENGINE=sherpa

RUN apt-get update \
 && apt-get install -y --no-install-recommends libportaudio2 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY servidor/requirements.txt servidor/requirements.txt
RUN pip install -r servidor/requirements.txt

COPY config.py models.py platform_utils.py pipeline.py recorder.py literal.py sherpa_asr.py whisper_cpp.py ./
COPY servidor/descargar_modelos.py servidor/worker.py servidor/
RUN python servidor/descargar_modelos.py

ENTRYPOINT ["python", "servidor/worker.py"]
