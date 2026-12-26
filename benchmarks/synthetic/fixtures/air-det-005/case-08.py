from airflow import DAG
dag = DAG("benchmark_air_det_005_08", default_args={"owner": "platform"}, tags=["domain:data", "owner:platform"])
import requests
requests.get("https://example.invalid")
