CREATE TABLE meta_basic (
    task_id VARCHAR(255),
    name VARCHAR(255),
    duration DECIMAL(6,2),
    started_at DATETIME(3) NULL COMMENT 'UTC task start',
    package VARCHAR(64) NULL,
    status VARCHAR(16) NULL COMMENT 'ok | timeout | error',
    outcome VARCHAR(16) NULL COMMENT 'set by celery-queue/analytics.py',
    INDEX idx_meta_basic_task_id (task_id),
    INDEX idx_meta_basic_started_at (started_at),
    INDEX idx_meta_basic_package_started_at (package, started_at),
    INDEX idx_meta_basic_package_outcome (package, outcome, started_at)  -- /stats all-time totals
);

CREATE TABLE meta_advanced (
    task_id VARCHAR(255),
    result BLOB,
    INDEX idx_meta_advanced_task_id (task_id)
);

SET wait_timeout = 60;

SET_GLOBAL max_connections = 1000;