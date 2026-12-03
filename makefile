.RECIPEPREFIX := >
.PHONY: test eval eval-mechanics eval-agent lint fmt

test:
> uv run pytest -q
> uv run python -m vesper.eval run --suite mechanics --backend langchain

eval:
> uv run python -m vesper.eval run --suite smoke

eval-mechanics:
> uv run python -m vesper.eval run --suite mechanics --backend langchain

eval-agent:
> uv run python -m vesper.eval run --backend langchain

lint:
> uv run ruff check .
> uv run ruff format --check .

fmt:
> uv run ruff format .

