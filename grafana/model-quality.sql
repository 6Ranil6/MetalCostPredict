CREATE TABLE IF NOT EXISTS model_quality (
    model_id text NOT NULL,
    run_id text NOT NULL,
    snapshot_id text NOT NULL,
    holdout_sha256 text NOT NULL,
    evaluated_at timestamptz NOT NULL,
    report jsonb NOT NULL,
    PRIMARY KEY (model_id, run_id)
);

CREATE INDEX IF NOT EXISTS model_quality_snapshot ON model_quality (snapshot_id, model_id, evaluated_at DESC);
