from airflow import DAG
dag = DAG("benchmark_air_det_001_40", default_args={"owner": "platform"}, tags=["domain:data", "owner:platform"])
