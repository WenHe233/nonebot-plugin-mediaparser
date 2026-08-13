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
        metadata_name = next(name for name in names if name.endswith(".dist-info/METADATA"))
        metadata = archive.read(metadata_name).decode("utf-8")

    expected = {
        "nonebot_plugin_media_parser/templates/card.css",
        "nonebot_plugin_media_parser/templates/card.html.jinja2",
        "nonebot_plugin_media_parser/templates/nga_card.css",
        "nonebot_plugin_media_parser/templates/nga_card.html.jinja2",
        "nonebot_plugin_media_parser/templates/twitter_card.css",
        "nonebot_plugin_media_parser/templates/twitter_card.html.jinja2",
    }
    assert expected <= names
    assert "Requires-Dist: nonebot-plugin-htmlrender<0.8.0,>=0.3.0" in metadata
    assert "Requires-Dist: playwright>=1.40.0" in metadata


def test_dockerfile_installs_chromium_through_python_module():
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")

    assert "python -m playwright install --with-deps chromium" in dockerfile


def test_docker_mirror_switch_covers_all_build_downloads():
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")

    assert dockerfile.count("ARG USE_CN_MIRROR=false") == 2
    assert "CN_APT_MIRROR" in dockerfile
    assert "CN_PYPI_INDEX_URL" in dockerfile
    assert "CN_PLAYWRIGHT_DOWNLOAD_HOST" in dockerfile
    assert "USE_CN_MIRROR: ${MEDIA_PARSER_BUILD_USE_CN_MIRROR:-false}" in compose
