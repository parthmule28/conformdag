FROM apache/airflow:3.4.1-python3.12@sha256:b988b8debfe3aa993395fb5d276547e50c0e4dd38f53ecac457cb38586b8e3e7

USER root
# The second update runs after the certificates are refreshed, so a missing index fails the build.
RUN apt-get update \
    && apt-get install -y --only-upgrade ca-certificates \
    && apt-get update --error-on=any \
    && ACCEPT_EULA=Y apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/* \
    # Loading DAGs needs neither, and the image scan refuses both: the Java libraries in Ray's archive for Java
    # workers, and the setuptools version that pip names.
    && cd /home/airflow/.local/lib/python3.12/site-packages \
    && rm -r ray/jars/ray_dist.jar pip \
    && rm -rf /usr/lib/python3/dist-packages/pip
COPY runtime/entrypoint.py /usr/local/bin/conformdag-runtime
RUN chmod 0555 /usr/local/bin/conformdag-runtime
USER airflow

ENV AIRFLOW__CORE__LOAD_EXAMPLES=False \
    AIRFLOW__DATABASE__SQL_ALCHEMY_CONN=sqlite:////tmp/airflow/airflow.db \
    PYTHONPATH=/home/airflow/.local/lib/python3.12/site-packages \
    PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["python", "/usr/local/bin/conformdag-runtime"]
