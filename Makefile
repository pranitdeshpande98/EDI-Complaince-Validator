.PHONY: test-ui setup up up-llm down migrate route load-cases api generate generate-small eval-billing eval-comms eval-tools eval-retrieval eval-baseline eval-dev eval-test eval-dev-claude eval-dev-groq test test-db lint fmt clean-data

setup:
	uv sync

up:
	docker compose up -d

up-llm:
	docker compose --profile llm up -d

down:
	docker compose down

migrate:
	uv run edi-price-migrate

route:
	uv run edi-price-route

generate:
	uv run synthgen --out data --seed 42

generate-small:
	uv run synthgen --out data --seed 42 --days 14 --pos-per-day 40

load-cases:
	uv run edi-price-load-cases --data data --days 14

api:
	uv run edi-price-api

eval-billing:
	uv run edi-price-eval-billing --data data

eval-comms:
	uv run edi-price-eval-comms --data data

eval-tools:
	uv run edi-price-eval-tools --data data

eval-retrieval:
	uv run edi-price-eval-retrieval --data data

eval-baseline:
	uv run edi-price-eval-agents --data data --split dev --provider baseline

eval-dev:
	set -a; . ./.env; set +a; uv run edi-price-eval-agents --data data --split dev --provider openai

eval-dev-claude:
	set -a; . ./.env; set +a; uv run edi-price-eval-agents --data data --split dev --provider anthropic

eval-dev-groq:
	set -a; . ./.env; set +a; uv run edi-price-eval-agents --data data --split dev --provider groq

eval-test:
	set -a; . ./.env; set +a; uv run edi-price-eval-agents --data data --split test --provider openai

test:
	uv run pytest -q

test-db:
	uv run pytest -q -m db

lint:
	uv run ruff check .

fmt:
	uv run ruff format . && uv run ruff check --fix .

clean-data:
	rm -rf data/inbox/edi/* data/inbox/sap_exports/* data/inbox/price_sheets/* data/documents/* data/labels data/eval data/master

test-ui:      # browser tests: needs `make up`, loaded cases, the API and the dashboard running
	uv run --group ui playwright install chromium
	uv run --group ui pytest e2e/ui
