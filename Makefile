.PHONY: install test

install:
	python3 -m venv .venv
	.venv/bin/pip install -U pip
	.venv/bin/pip install -e .

test:
	PYTHONPATH=neurons:. .venv/bin/python -m pytest -q tests
