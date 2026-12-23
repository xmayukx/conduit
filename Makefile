.PHONY: up down test lint migrate dev reconcile seed bench
up: ; docker compose up --build
down: ; docker compose down
dev: ; uv run uvicorn conduit.main:app --reload
migrate: ; uv run alembic upgrade head
test: ; uv run pytest -q
lint: ; uv run ruff check . && uv run ruff format --check .
reconcile: ; uv run python -m conduit.reconcile
seed: ; uv run python scripts/seed.py
bench:
	for w in 1 4; do uv run python bench/run.py capacity $$w; done
	uv run python bench/run.py flow
	uv run python bench/run.py idempotency
	for f in refused reset slow blackhole; do uv run python bench/run.py chaos $$f; done
	uv run python bench/run.py report
