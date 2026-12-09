import click
from pydantic import ValidationError

from mixtapematrix.commands.cache import cache_group
from mixtapematrix.commands.completions import completions
from mixtapematrix.commands.describe import describe_group
from mixtapematrix.commands.list import list_group
from mixtapematrix.commands.run import init, run
from mixtapematrix.config import CONFIG_FILENAME
from mixtapematrix.service import MixtapeMatrix
from mixtapematrix.web.server import serve

__all__ = ["MixtapeMatrix", "cli"]


class MixtapeGroup(click.Group):
    def invoke(self, ctx: click.Context):
        """Report an invalid config as a one-line error instead of a traceback."""
        try:
            return super().invoke(ctx)
        except ValidationError as e:
            problems = []
            for error in e.errors():
                message = error["msg"].removeprefix("Value error, ")
                where = ".".join(map(str, error["loc"]))
                problems.append(f"{where}: {message}" if where else message)
            raise click.ClickException(
                f"Invalid config: {'; '.join(problems)}"
            ) from None


@click.group(cls=MixtapeGroup, invoke_without_command=True)
@click.option("--web", is_flag=True, help="Build a matrix file in your browser")
@click.option(
    "--config",
    type=click.Path(dir_okay=False),
    help="With --web: the matrix file to open  [default: matrix.yaml]",
)
@click.option(
    "--port",
    type=click.IntRange(0, 65535),
    help="With --web: the port to listen on  [default: any free port]",
)
@click.option("--no-browser", is_flag=True, help="With --web: only print the URL")
@click.pass_context
def cli(ctx, web, config, port, no_browser):
    """Copy and transform music files according to a matrix YAML config."""
    if web:
        if ctx.invoked_subcommand is not None:
            raise click.UsageError("--web cannot be combined with a command.")
        serve(config or CONFIG_FILENAME, port or 0, open_browser=not no_browser)
        return
    if config is not None or port is not None or no_browser:
        raise click.UsageError(
            "--config, --port and --no-browser belong to --web; "
            "commands take their options after the command name."
        )
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())
        ctx.exit(1)


cli.add_command(cache_group)
cli.add_command(describe_group)
cli.add_command(list_group)
cli.add_command(run)
cli.add_command(init)
cli.add_command(completions)
