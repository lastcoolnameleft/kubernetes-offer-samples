FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt /app/requirements.txt
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=billing-contract vote_usage.py /app/vote_usage.py
COPY marketplace_simulator.py /app/
COPY templates/ /app/templates/
COPY static/ /app/static/

CMD ["gunicorn", "--bind=0.0.0.0:8082", "--workers=1", "--threads=4", "--timeout=60", "marketplace_simulator:create_app()"]
