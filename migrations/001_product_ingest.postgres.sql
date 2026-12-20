CREATE TABLE IF NOT EXISTS product_ingest (
    id               BIGSERIAL PRIMARY KEY,
    category         VARCHAR(50)  NOT NULL,
    source           VARCHAR(100) NOT NULL,
    brand            VARCHAR(100) NOT NULL,
    model_name       VARCHAR(255) NOT NULL,
    normalized_name  VARCHAR(255) NOT NULL,
    status           VARCHAR(30)  NOT NULL DEFAULT 'discovered',
    launch_status    VARCHAR(30),
    launch_date      DATE,
    source_url       TEXT,
    raw_data         JSONB,
    clean_data       JSONB,
    cms_product_id   VARCHAR(100),
    ai_provider      VARCHAR(100),
    error_message    TEXT,
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_ingest_cat_brand_name UNIQUE (category, brand, normalized_name)
);
CREATE INDEX IF NOT EXISTS ix_ingest_category_status ON product_ingest (category, status);
