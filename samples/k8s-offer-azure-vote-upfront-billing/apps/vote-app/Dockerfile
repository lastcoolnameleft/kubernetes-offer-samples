FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt /app/requirements.txt
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -r requirements.txt

COPY --from=billing-contract vote_usage.py /app/vote_usage.py
COPY . /app/

CMD ["gunicorn", "--bind=0.0.0.0:80", "--threads=4", "main:app"]