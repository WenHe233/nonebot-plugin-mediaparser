import subprocess
import sys
import zipfile
from pathlib import Path


def test_wheel_contains_all_templates(tmp_path):
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--wheel-dir",
            str(tmp_path),
            str(root),
        ],
        check=True,
        cwd=tmp_path,
    )
    wheel = next(tmp_path.glob("nonebot_plugin_media_parser-*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())

    expected = {
        "nonebot_plugin_media_parser/templates/card.css",
        "nonebot_plugin_media_parser/templates/card.html.jinja2",
        "nonebot_plugin_media_parser/templates/nga_card.css",
        "nonebot_plugin_media_parser/templates/nga_card.html.jinja2",
        "nonebot_plugin_media_parser/templates/twitter_card.css",
        "nonebot_plugin_media_parser/templates/twitter_card.html.jinja2",
    }
    assert expected <= names
