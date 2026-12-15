import os
import pathlib

import joblib
import pandas as pd
import sqlalchemy as sa
from evidently import DataDefinition, Dataset, Report
from evidently.metrics import DriftedColumnsCount, MissingValueCount, ValueDrift
from prefect import flow, task
from prefect.cache_policies import NO_CACHE

MODELS_DIR = pathlib.Path("models")
DATA_DIR = pathlib.Path("data")


@task(cache_policy=NO_CACHE)
def setup_table(engine):
    with engine.begin() as connection:
        connection.execute(sa.text("""
        DROP TABLE IF EXISTS metrics;
        CREATE TABLE metrics (
            created_at TIMESTAMPTZ,
            prediction_drift FLOAT,
            num_drifted_columns INTEGER,
            share_missing_values FLOAT
        );
        """))

@task
def calculate_metrics(model, current_data, reference_data):
    num_features = [
        "passenger_count",
        "trip_distance",
        "fare_amount",
        "total_amount",
    ]
    cat_features = [
        "PULocationID",
        "DOLocationID",
    ]

    data_definition = DataDefinition(
        numerical_columns=num_features + ["prediction"],
        categorical_columns=cat_features,
    )

    report = Report(
        metrics=[
            ValueDrift(column="prediction"),
            DriftedColumnsCount(),
            MissingValueCount(column="prediction"),
        ]
    )

    current_data["prediction"] = model.predict(
        current_data[num_features + cat_features].fillna(0)
    )

    current_dataset = Dataset.from_pandas(
        data=current_data,
        data_definition=data_definition,
    )
    reference_dataset = Dataset.from_pandas(
        data=reference_data,
        data_definition=data_definition,
    )

    result = report.run(
        reference_data=reference_dataset,
        current_data=current_dataset,
    ).dict()

    return {
        "prediction_drift": result["metrics"][0]["value"],
        "num_drifted_columns": result["metrics"][1]["value"]["count"],
        "share_missing_values": result["metrics"][2]["value"]["share"]
    }


@task
def calculate_metrics_backfill(model, data, reference_data):
    return pd.DataFrame([
        {"created_at": created_at.tz_localize("America/New_York"),
         **calculate_metrics(model, current_data, reference_data)}
        for created_at, current_data in data.groupby(
            pd.Grouper(key="lpep_pickup_datetime", freq="D")
        )
    ])

@task(cache_policy=NO_CACHE)
def insert_data(data, engine):
    with engine.begin() as connection:
        data.to_sql(
            name="metrics",
            con=connection,
            if_exists="append",
            index=False,
            method="multi",
            chunksize=10_000
        )

@flow
def batch_monitoring():
    engine = sa.create_engine(url=os.environ["MONITORING_DB_CONNECTION_URL"])

    model = joblib.load(MODELS_DIR / 'lin_reg.bin.gz')
    reference_data = pd.read_parquet(DATA_DIR / 'reference.parquet')
    raw_data = (
        pd.read_parquet(DATA_DIR / 'green_tripdata_2022-02.parquet')
        .query("'2022-02-01' <= lpep_pickup_datetime < '2022-03-01'")
    )

    setup_table(engine)
    metrics = calculate_metrics_backfill(model, raw_data, reference_data)
    insert_data(metrics, engine)


if __name__ == "__main__":
    batch_monitoring()
