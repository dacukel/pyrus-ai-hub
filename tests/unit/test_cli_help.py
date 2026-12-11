from typer.testing import CliRunner

from app.cli import app


def test_cli_help_renders_without_click_typer_metavar_error() -> None:
    result = CliRunner().invoke(app, ["--help"])

    assert result.exit_code == 0, result.stdout or result.exception
    assert "Usage:" in result.stdout
