-- All pipeline tables for MySQL 5.7.8+ / 8.x, generated from core/db.py.
-- Normally you don't need this file: `python -m jobs.run init-db` creates the same tables.
-- Use it only if your DB user may not create tables and a DBA must run the SQL.

CREATE TABLE IF NOT EXISTS ai_calls (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	run_id BIGINT, 
	created_at DATETIME NOT NULL, 
	purpose VARCHAR(40), 
	kind VARCHAR(10), 
	provider VARCHAR(200), 
	model VARCHAR(100), 
	ok INTEGER NOT NULL, 
	status INTEGER, 
	error TEXT, 
	input_tokens INTEGER, 
	output_tokens INTEGER, 
	images INTEGER, 
	seconds FLOAT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS ingest_runs (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	category VARCHAR(50) NOT NULL, 
	kind VARCHAR(30) NOT NULL, 
	`trigger` VARCHAR(30) NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	started_at DATETIME NOT NULL, 
	finished_at DATETIME, 
	summary JSON, 
	alerts JSON, 
	error TEXT, 
	progress JSON, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE INDEX ix_runs_category_started ON ingest_runs (category, started_at);

CREATE TABLE IF NOT EXISTS product_images (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	product_id BIGINT NOT NULL, 
	position INTEGER NOT NULL, 
	source_url VARCHAR(700) NOT NULL, 
	local_path TEXT, 
	sha256 VARCHAR(64), 
	width INTEGER, 
	height INTEGER, 
	check_status VARCHAR(20) NOT NULL, 
	check_reason TEXT, 
	kind VARCHAR(20), 
	colour VARCHAR(100), 
	colour_suggested INTEGER, 
	view VARCHAR(20), 
	hexacode VARCHAR(7), 
	filename VARCHAR(255), 
	alt VARCHAR(255), 
	`role` VARCHAR(20), 
	gallery_id VARCHAR(100), 
	gallery_url TEXT, 
	upload_status VARCHAR(20) NOT NULL, 
	error TEXT, 
	created_at DATETIME NOT NULL DEFAULT now(), 
	updated_at DATETIME NOT NULL DEFAULT now(), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_images_product_url UNIQUE (product_id, source_url)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE INDEX ix_images_product ON product_images (product_id);

CREATE TABLE IF NOT EXISTS product_ingest (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	category VARCHAR(50) NOT NULL, 
	source VARCHAR(100) NOT NULL, 
	brand VARCHAR(100) NOT NULL, 
	model_name VARCHAR(255) NOT NULL, 
	normalized_name VARCHAR(255) NOT NULL, 
	status VARCHAR(30) NOT NULL, 
	launch_status VARCHAR(30), 
	launch_date DATE, 
	source_url TEXT, 
	raw_data JSON, 
	clean_data JSON, 
	cms_product_id VARCHAR(100), 
	ai_provider VARCHAR(100), 
	error_message TEXT, 
	created_at DATETIME NOT NULL DEFAULT now(), 
	updated_at DATETIME NOT NULL DEFAULT now(), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_ingest_cat_brand_name UNIQUE (category, brand, normalized_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE INDEX ix_ingest_category_status ON product_ingest (category, status);
