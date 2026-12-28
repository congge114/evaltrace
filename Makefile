.PHONY: start dev test build gate sdk-demo clean

PYTHON := backend/.venv/bin/python
PYTEST := backend/.venv/bin/pytest

start:
	./start.sh

dev:
	@echo "Terminal 1: PYTHONPATH=. backend/.venv/bin/uvicorn backend.app.main:app --reload --port 8000"
	@echo "Terminal 2: cd frontend && npm run dev"

test:
	PYTHONPATH=. $(PYTEST) -v backend/tests

build:
	cd frontend && npm run build

gate:
	PYTHONPATH=. $(PYTHON) -m backend.cli run examples/sample-canary-suite.yaml \
		--targets baseline-q8 --no-save-db --concurrency 4 --repeat 2 \
		--max-regressions 0 --min-pass-rate 0.8 --max-p95-ms 2500

sdk-demo:
	PYTHONPATH=. $(PYTHON) sdk/example_agent.py

clean:
	rm -rf .pytest_cache backend/.pytest_cache frontend/dist
