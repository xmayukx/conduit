.PHONY: up down test lint migrate dev
up: ; docker compose up --build
down: ; docker compose down
dev: ; uv run uvicorn conduit.main:app --reload
migrate: ; uv run alembic upgrade head
test: ; uv run pytest -q
lint: ; uv run ruff check . && uv run ruff format --check .
