import json
from pathlib import Path

import click

from mixtapematrix.config import CONFIG_FILENAME, SCHEMA_FILENAME, ConfigFile
from mixtapematrix.lock import locked
from mixtapematrix.options import library_options


@click.command()
@library_options()
@click.option(
    "--prune",
    is_flag=True,
    help="Delete destination files that no matrix copied (off by default)",
)
def run(matrix, prune):
    """Run the matrix described by a configuration file."""
    matrix.run(prune=prune)


@click.command()
@click.option("--force", is_flag=True, help="Overwrite an existing matrix.yaml")
@click.option(
    "--no-json-schema",
    is_flag=True,
    help="Skip writing matrix.schema.json",
)
@click.option(
    "--schema-only",
    is_flag=True,
    help="Write only matrix.schema.json, leaving matrix.yaml untouched",
)
@locked
def init(no_json_schema, force, schema_only):
    """Create a default matrix.yaml and matrix.schema.json in the current directory."""
    if schema_only and (no_json_schema or force):
        raise click.UsageError(
            "--schema-only cannot be combined with --no-json-schema or --force."
        )
    if not schema_only:
        config_path = Path(CONFIG_FILENAME)
        if config_path.exists() and not force:
            raise click.ClickException(
                f"Configuration file already exists at {CONFIG_FILENAME}. "
                "Use --force to overwrite it."
            )
        config_path.write_text(ConfigFile.default_config_yaml(not no_json_schema))
        click.echo(f"Default configuration file created at {CONFIG_FILENAME}")
    if not no_json_schema:
        # The schema is derived from the models, so it is always refreshed.
        schema = json.dumps(ConfigFile.model_json_schema(), indent=2) + "\n"
        Path(SCHEMA_FILENAME).write_text(schema)
        click.echo(f"JSON Schema written to {SCHEMA_FILENAME}")
