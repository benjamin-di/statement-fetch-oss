.PHONY: check

TEST_ARGS ?=

check:
	uv run --extra pdf --with "pytest>=8,<10" pytest -q $(TEST_ARGS)
	uv run --with "mypy>=1.14,<2" mypy --ignore-missing-imports src/statement_fetch
	uv run --with "ruff>=0.9,<1" ruff check src tests
