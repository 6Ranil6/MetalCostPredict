FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends git libgomp1 \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/airflow-venv \
    && /opt/airflow-venv/bin/pip install --no-cache-dir "apache-airflow==3.2.2" \
       --constraint https://raw.githubusercontent.com/apache/airflow/constraints-3.2.2/constraints-3.12.txt

COPY requirements.txt /tmp/pipeline-requirements.txt
RUN python -m venv /opt/metal-venv \
    && /opt/metal-venv/bin/pip install --no-cache-dir -r /tmp/pipeline-requirements.txt

RUN useradd --uid 50000 --gid 0 --home-dir /opt/airflow --create-home airflow \
    && chmod g+w /opt/airflow

ENV AIRFLOW_HOME=/opt/airflow
ENV PATH=/opt/airflow-venv/bin:$PATH
WORKDIR /opt/airflow
USER 50000:0

ENTRYPOINT ["airflow"]
CMD ["standalone"]
