.PHONY: db install migrate seed run test lint check

db:            ## start Postgres (docker compose; see README for a plain docker run)
	docker compose up -d db

install:
	uv sync

migrate:
	uv run python manage.py migrate

seed:
	uv run python manage.py seed_demo

run:
	uv run python manage.py runserver

test:
	uv run pytest --cov --cov-report=term

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy .

check: lint test
