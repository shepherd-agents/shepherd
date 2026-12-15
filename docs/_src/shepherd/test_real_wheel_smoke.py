"""Guard the documented imports in a subprocess isolated from prototype shims."""

import subprocess
import textwrap
from pathlib import Path


def test_docs_symbols_exist_in_the_real_wheel(wheel_python: Path) -> None:
    """Verify the import origin and the primary task and grant exports."""
    script = textwrap.dedent(
        """
        from importlib.metadata import distribution
        from importlib.util import find_spec
        from pathlib import Path

        import shepherd as sp

        installed = distribution("shepherd-ai").locate_file("shepherd/__init__.py")
        assert Path(sp.__file__).samefile(installed)
        assert find_spec("shepherd.providers") is None

        for name in (
            "task", "workspace", "open", "May", "GitRepo", "ReadOnly", "ReadWrite",
            "agent", "AgentSpec", "TaskRepo", "WorkspaceTask",
            "ShepherdWorkspace", "WorkspaceRun", "RunOutput", "Changeset",
        ):
            assert hasattr(sp, name), name
        assert not hasattr(sp, "GitRepoPath")
        assert sp.__version__
        """
    )
    result = subprocess.run(
        [wheel_python, "-I", "-c", script], capture_output=True, text=True, cwd=wheel_python.parent, check=False
    )
    assert result.returncode == 0, result.stderr + result.stdout
