from airflow import DAG
dag = DAG("benchmark_air_det_006_18", default_args={"owner": "platform"}, tags=["domain:data", "owner:platform"])
from airflow.operators.python import PythonOperator
PythonOperator(task_id="task", dag=dag, python_callable=print)
