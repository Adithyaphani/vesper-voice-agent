.RECIPEPREFIX := >
.PHONY: test eval lint fmt eval-agent

test:
> uv run pytest -q

eval:
> uv run python -m vesper.eval run --suite smoke

eval-agent:
> uv run python -m vesper.eval run --backend langchain

lint:
> uv run ruff check .
> uv run ruff format --check .

fmt:
> uv run ruff format .

