import json
import subprocess
import sys
import zipfile
from pathlib import Path

import yaml


def test_wheel_contains_templates_and_font_manifest(tmp_path):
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
        metadata_prefix = metadata_name.rsplit("/", 1)[0] + "/"
        metadata = archive.read(metadata_name).decode("utf-8")
        manifest = json.loads(archive.read("nonebot_plugin_media_parser/resources/fonts.json"))

    expected = {
        "nonebot_plugin_media_parser/templates/card.css",
        "nonebot_plugin_media_parser/templates/card.html.jinja2",
        "nonebot_plugin_media_parser/templates/nga_card.css",
        "nonebot_plugin_media_parser/templates/nga_card.html.jinja2",
        "nonebot_plugin_media_parser/templates/twitter_card.css",
        "nonebot_plugin_media_parser/templates/twitter_card.html.jinja2",
        "nonebot_plugin_media_parser/templates/xiaohongshu_card.css",
        "nonebot_plugin_media_parser/templates/xiaohongshu_card.html.jinja2",
        "nonebot_plugin_media_parser/templates/xiaoheihe_card.css",
        "nonebot_plugin_media_parser/templates/xiaoheihe_card.html.jinja2",
        "nonebot_plugin_media_parser/templates/github_readme.css",
        "nonebot_plugin_media_parser/templates/github_readme.html.jinja2",
        "nonebot_plugin_media_parser/resources/fonts.json",
    }
    assert expected <= names
    assert "Requires-Dist: nonebot-adapter-telegram" in metadata
    assert "Requires-Dist: nonebot2[httpx]" in metadata
    assert "Requires-Dist: nonebot-plugin-htmlrender<0.8.0,>=0.3.0" in metadata
    assert "Requires-Dist: playwright>=1.40.0" in metadata
    assert "Requires-Dist: fonttools[woff]" in metadata
    assert manifest["fonts"]
    assert not any(name.endswith((".ttf", ".otf", ".woff2")) for name in names)
    assert all(
        name.startswith("nonebot_plugin_media_parser/") or name.startswith(metadata_prefix)
        for name in names
    )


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


def test_github_actions_docker_workflow_and_compose_image():
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github" / "workflows" / "docker.yml").read_text("utf-8"))
    compose = yaml.safe_load((root / "docker-compose.yml").read_text("utf-8"))

    triggers = workflow.get("on") or workflow.get(True)
    assert "master" in triggers["push"]["branches"]
    assert "v*" in triggers["push"]["tags"]
    assert "master" in triggers["pull_request"]["branches"]
    assert "workflow_dispatch" in triggers

    jobs = workflow["jobs"]
    assert "test" in jobs
    assert "docker" in jobs
    assert jobs["docker"]["needs"] == "test"
    assert jobs["docker"]["permissions"] == {"contents": "read", "packages": "write"}

    docker_steps = jobs["docker"]["steps"]
    meta_step = next(step for step in docker_steps if step.get("id") == "meta")
    assert meta_step["with"]["images"] == "ghcr.io/${{ github.repository }}"

    build_steps = [
        step
        for step in docker_steps
        if str(step.get("uses", "")).startswith("docker/build-push-action@")
    ]
    assert build_steps
    assert all(step["with"]["platforms"] == "linux/amd64" for step in build_steps)

    nonebot_service = compose["services"]["nonebot"]
    assert (
        nonebot_service["image"]
        == "${MEDIA_PARSER_IMAGE:-ghcr.io/wenhe233/nonebot-plugin-mediaparser:latest}"
    )
    assert "build" in nonebot_service
