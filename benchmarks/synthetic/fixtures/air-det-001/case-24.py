from airflow import DAG
dag = DAG("benchmark_air_det_001_24", default_args={"owner": "platform"}, tags=["domain:data", "owner:platform"])
