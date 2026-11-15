FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY aquarea_mqtt_bridge.py .

CMD ["python", "aquarea_mqtt_bridge.py"]
