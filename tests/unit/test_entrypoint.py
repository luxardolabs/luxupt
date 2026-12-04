"""The image's start script runs the command it is given, and only starts the server without one.

The deploy migrates with `compose run <service> alembic … upgrade head`, which replaces CMD and keeps
this ENTRYPOINT: a start script that ignored its arguments would start a second copy of the app on
the live database instead of migrating, and never exit.
"""

import subprocess
from pathlib import Path

ENTRYPOINT = Path(__file__).resolve().parents[2] / "entrypoint.sh"


def test_a_given_command_runs_and_its_exit_code_is_the_scripts() -> None:
    ran = subprocess.run(
        ["sh", str(ENTRYPOINT), "sh", "-c", "echo migrated; exit 3"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert ran.stdout.strip() == "migrated"
    assert ran.returncode == 3
