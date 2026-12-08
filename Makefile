.PHONY: install test demo demo-publish run check clean

PYTHON ?= python3

install:
	$(PYTHON) -m pip install -r requirements-dev.txt

check:
	$(PYTHON) -m compileall -q app examples tests

test: check
	PYTHONPATH=. $(PYTHON) -m pytest tests/ -q

demo:
	PYTHONPATH=. $(PYTHON) examples/run_demo.py

demo-publish:
	PYTHONPATH=. $(PYTHON) examples/run_publish_demo.py

run:
	PYTHONPATH=. $(PYTHON) -m uvicorn app.main:app --host 0.0.0.0 --port 8080

clean:
	rm -rf .pytest_cache app/**/__pycache__ examples/__pycache__ tests/__pycache__
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
