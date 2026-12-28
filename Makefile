.PHONY: sync run test eval demo http-demo

sync:
	uv sync

run:
	uv run uvicorn app.main:app --reload --port 8000

test:
	uv run pytest -q

eval:
	uv run python -m app.evaluation

demo:
	uv run python scripts/demo_flow.py

http-demo:
	uv run python scripts/http_demo.py
