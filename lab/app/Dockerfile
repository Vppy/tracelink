FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=UTC

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY common.py frontend.py api.py db_service.py loadgen.py /app/

# run with: python -u <service>.py  (TL_PORT selects the listen port)
CMD ["python", "-u", "frontend.py"]
