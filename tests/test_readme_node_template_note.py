"""
The README must not offer `helm/openddil-node/` as an installable chart while
the folder has no Chart.yaml. No container, no port.

When the folder gets a Chart.yaml (or is removed), the note goes and this test
is changed with it.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FOLDER = ROOT / "helm" / "openddil-node"
NOTE = "cannot be installed as it stands"


def _readme() -> str:
    return (ROOT / "README.md").read_text(encoding="utf-8")


def test_readme_says_the_node_template_folder_cannot_be_installed_while_it_has_no_chart_file():
    names_folder = "helm/openddil-node" in _readme()
    has_chart_file = (FOLDER / "Chart.yaml").is_file()
    if names_folder and not has_chart_file:
        assert NOTE in _readme(), (
            "the README offers helm/openddil-node, the folder has no Chart.yaml, "
            "and the README does not say it cannot be installed")


def test_note_is_gone_once_the_folder_can_be_installed_or_is_removed():
    if (FOLDER / "Chart.yaml").is_file() or not FOLDER.is_dir():
        assert NOTE not in _readme(), "the note is stale: the folder has a Chart.yaml or is gone"


def test_readme_does_not_say_the_folder_applies_the_schema_while_it_cannot_be_installed():
    if "helm/openddil-node" in _readme() and not (FOLDER / "Chart.yaml").is_file():
        assert "automatically applies schema contracts" not in _readme(), (
            "the README says the folder applies the schema by itself, "
            "beside the note that it cannot be installed")


def test_no_readme_line_calls_the_folder_a_helm_chart_while_it_has_no_chart_file():
    if (FOLDER / "Chart.yaml").is_file():
        return
    for number, line in enumerate(_readme().splitlines(), start=1):
        if "helm/openddil-node" in line:
            assert "Helm chart" not in line, (
                f"README line {number} calls helm/openddil-node a Helm chart, "
                "and the folder has no Chart.yaml")
