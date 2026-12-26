from airflow import DAG
dag = DAG("benchmark_air_det_002_27", default_args={"owner": "platform"}, tags=["domain:data", "owner:platform"])
