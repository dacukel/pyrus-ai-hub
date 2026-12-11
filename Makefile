.PHONY: build up down logs migrate test lint typecheck smoke

build:
	docker compose build

up:
	docker compose up -d

down:
	docker compose down

logs:
	docker compose logs -f --tail=200

migrate:
	docker compose run --rm api alembic upgrade head

test:
	docker compose exec api pytest -q

lint:
	docker compose run --rm api ruff check .

typecheck:
	docker compose run --rm api mypy app

smoke:
	bash scripts/smoke_test.sh
