from airflow import DAG
dag = DAG("benchmark_air_det_002_21", default_args={"owner": "platform"}, tags=["domain:data", "owner:platform"])
