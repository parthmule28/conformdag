from airflow import DAG
dag = DAG("benchmark_air_det_001_36", default_args={"owner": "platform"}, tags=["domain:data", "owner:platform"])
