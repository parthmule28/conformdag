from datetime import timedelta
from airflow import DAG
dag = DAG("benchmark_air_det_003_20", default_args={"owner": "platform"}, tags=["domain:data", "owner:platform"])
from airflow.operators.empty import EmptyOperator
EmptyOperator(task_id="task", dag=dag, execution_timeout=timedelta(seconds=86401))
