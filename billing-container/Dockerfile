FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt /app/requirements.txt
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -r requirements.txt

COPY contract/ /app/
COPY src/ /app/

CMD ["python", "worker.py"]
