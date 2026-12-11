# uv + ruff

Rust-powered Python tooling without rewriting skill-predator in Rust.

## Install (once)

```powershell
winget install astral-sh.uv
# or: powershell -ExecutionPolicy Bypass -c "irm https://astral.sh/uv/install.ps1 | iex"
uv tool install ruff
```

## Use in this repo

```powershell
cd C:\Github_Personal\skill-predator
uvx ruff check skill_predator tests
uvx ruff format --check skill_predator tests
```

`pyproject.toml` configures Ruff. Do not auto-format the whole tree without review.
