#!/usr/bin/env python3
"""Convert a Tencent/XMind archive into an editable Feishu whiteboard bundle.

The local build path uses only the Python standard library. The optional push
path shells out to lark-cli so OAuth credentials never pass through this
script.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import math
import mimetypes
import os
import subprocess
import sys
import textwrap
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable


CARD_WIDTH = 300.0
CARD_PADDING_X = 18.0
CARD_PADDING_Y = 13.0
LINE_HEIGHT = 22.0
HORIZONTAL_GAP = 430.0
VERTICAL_GAP = 28.0
IMAGE_GAP = 14.0
IMAGE_MAX_WIDTH = 300.0
IMAGE_MAX_HEIGHT = 360.0
CANVAS_MARGIN = 80.0


@dataclass
class ImageRef:
    path: str
    width: float
    height: float
    original_width: float | None = None
    original_height: float | None = None
    placeholder: str = ""
    display_width: float = 0
    display_height: float = 0


@dataclass
class Topic:
    source_id: str
    title: str
    deleted: bool = False
    images: list[ImageRef] = field(default_factory=list)
    children: list["Topic"] = field(default_factory=list)
    parent: "Topic | None" = field(default=None, repr=False)
    depth: int = 0
    ordinal: int = 0
    group_id: str = ""
    shape_id: str = ""
    image_ids: list[str] = field(default_factory=list)
    card_height: float = 0
    own_height: float = 0
    subtree_height: float = 0
    x: float = 0
    y: float = 0

    @property
    def center_y(self) -> float:
        return self.y + self.card_height / 2


@dataclass
class Workbook:
    source: Path
    title: str
    root: Topic
    relationships: list[dict[str, Any]]
    resources: list[str]
    used_resources: list[str]
    orphan_resources: list[str]
    archive_size: int
    archive_sha256: str

    @property
    def topics(self) -> list[Topic]:
        return list(walk_topics(self.root))


def walk_topics(root: Topic) -> Iterable[Topic]:
    yield root
    for child in root.children:
        yield from walk_topics(child)


def safe_resource_name(name: str) -> str:
    pure = PurePosixPath(name)
    if pure.is_absolute() or ".." in pure.parts or not pure.parts:
        raise ValueError(f"不安全的压缩包资源路径：{name}")
    return pure.as_posix()


def strip_xap(value: str) -> str:
    return value[4:] if value.startswith("xap:") else value


def placeholder_for(resource_path: str) -> str:
    digest = hashlib.sha1(resource_path.encode("utf-8")).hexdigest()[:16]
    return f"__IMAGE_TOKEN_{digest}__"


def archive_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _topic_from_tdoc(raw: dict[str, Any], parent: Topic | None = None) -> Topic:
    images: list[ImageRef] = []
    for image in raw.get("images") or []:
        resource_path = safe_resource_name(strip_xap(str(image.get("url", ""))))
        if not resource_path:
            continue
        width = float(image.get("w") or image.get("ow") or 600)
        height = float(image.get("h") or image.get("oh") or 400)
        images.append(
            ImageRef(
                path=resource_path,
                width=width,
                height=height,
                original_width=_optional_float(image.get("ow")),
                original_height=_optional_float(image.get("oh")),
                placeholder=placeholder_for(resource_path),
            )
        )

    topic = Topic(
        source_id=str(raw.get("id") or uuid.uuid4()),
        title=str(raw.get("title") or "（无标题）"),
        deleted=bool((raw.get("style") or {}).get("deleteline")),
        images=images,
        parent=parent,
    )
    attached = ((raw.get("children") or {}).get("attached") or [])
    topic.children = [_topic_from_tdoc(child, topic) for child in attached]
    return topic


def _topic_from_standard(raw: dict[str, Any], parent: Topic | None = None) -> Topic:
    images: list[ImageRef] = []
    image = raw.get("image")
    if image and image.get("src"):
        resource_path = safe_resource_name(strip_xap(str(image["src"])))
        images.append(
            ImageRef(
                path=resource_path,
                width=float(image.get("width") or 600),
                height=float(image.get("height") or 400),
                placeholder=placeholder_for(resource_path),
            )
        )
    topic = Topic(
        source_id=str(raw.get("id") or uuid.uuid4()),
        title=str(raw.get("title") or "（无标题）"),
        images=images,
        parent=parent,
    )
    attached = ((raw.get("children") or {}).get("attached") or [])
    topic.children = [_topic_from_standard(child, topic) for child in attached]
    return topic


def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    return float(value)


def load_workbook(source: Path) -> Workbook:
    if not source.is_file():
        raise FileNotFoundError(source)
    if not zipfile.is_zipfile(source):
        raise ValueError(f"不是有效的 XMind/ZIP 文件：{source}")

    with zipfile.ZipFile(source) as archive:
        names = set(archive.namelist())
        standard: list[dict[str, Any]] = []
        if "content.json" in names:
            standard = json.loads(archive.read("content.json"))

        if "tdoc-content.json" in names:
            tdoc = json.loads(archive.read("tdoc-content.json"))
            sheets = tdoc.get("content") or []
            if not sheets or "rootTopic" not in sheets[0]:
                raise ValueError("tdoc-content.json 缺少 rootTopic")
            root = _topic_from_tdoc(sheets[0]["rootTopic"])
        elif standard:
            root = _topic_from_standard(standard[0]["rootTopic"])
        else:
            raise ValueError("暂不支持：压缩包中没有 content.json 或 tdoc-content.json")

        relationships = standard[0].get("relationships", []) if standard else []
        resources = sorted(
            safe_resource_name(name)
            for name in names
            if name.startswith("resources/") and not name.endswith("/")
        )

    used = sorted({image.path for topic in walk_topics(root) for image in topic.images})
    missing = sorted(set(used) - set(resources))
    if missing:
        raise ValueError(f"节点引用了缺失图片：{', '.join(missing)}")

    return Workbook(
        source=source,
        title=root.title,
        root=root,
        relationships=relationships,
        resources=resources,
        used_resources=used,
        orphan_resources=sorted(set(resources) - set(used)),
        archive_size=source.stat().st_size,
        archive_sha256=archive_sha256(source),
    )


def estimated_lines(text: str, capacity: int = 18) -> list[str]:
    normalized = " ".join(text.split()) or "（无标题）"
    lines = textwrap.wrap(
        normalized,
        width=capacity,
        break_long_words=True,
        break_on_hyphens=False,
        replace_whitespace=True,
    )
    return lines or [normalized]


def prepare_layout(workbook: Workbook) -> None:
    topics = workbook.topics
    for ordinal, topic in enumerate(topics, start=1):
        topic.ordinal = ordinal
        topic.depth = 0 if topic.parent is None else topic.parent.depth + 1
        topic.group_id = f"g{ordinal:04d}"
        topic.shape_id = f"n{ordinal:04d}"
        topic.image_ids = [f"i{ordinal:04d}_{index + 1}" for index in range(len(topic.images))]
        font_capacity = 15 if topic.depth == 0 else 18
        topic.card_height = max(
            58.0,
            CARD_PADDING_Y * 2 + LINE_HEIGHT * len(estimated_lines(topic.title, font_capacity)),
        )
        image_total = 0.0
        for image in topic.images:
            ratio = min(
                1.0,
                IMAGE_MAX_WIDTH / max(image.width, 1),
                IMAGE_MAX_HEIGHT / max(image.height, 1),
            )
            image.display_width = max(80.0, image.width * ratio)
            image.display_height = max(60.0, image.height * ratio)
            image_total += IMAGE_GAP + image.display_height
        topic.own_height = topic.card_height + image_total

    def measure(topic: Topic) -> float:
        children_height = 0.0
        for child in topic.children:
            children_height += measure(child)
        if topic.children:
            children_height += VERTICAL_GAP * (len(topic.children) - 1)
        topic.subtree_height = max(topic.own_height, children_height)
        return topic.subtree_height

    def place(topic: Topic, top: float) -> None:
        topic.x = CANVAS_MARGIN + topic.depth * HORIZONTAL_GAP
        topic.y = top + (topic.subtree_height - topic.own_height) / 2
        children_height = sum(child.subtree_height for child in topic.children)
        if topic.children:
            children_height += VERTICAL_GAP * (len(topic.children) - 1)
        cursor = top + (topic.subtree_height - children_height) / 2
        for child in topic.children:
            place(child, cursor)
            cursor += child.subtree_height + VERTICAL_GAP

    measure(workbook.root)
    place(workbook.root, CANVAS_MARGIN)


def topic_palette(topic: Topic) -> tuple[str, str, str, int, str]:
    if topic.deleted:
        return "#F2F3F5", "#A6A6A6", "#8F959E", 14, "regular"
    if topic.depth == 0:
        return "#2972F4", "#2972F4", "#FFFFFF", 22, "bold"
    if topic.depth == 1:
        return "#EAF2FF", "#4E83FD", "#1F2329", 18, "bold"
    if topic.depth == 2:
        return "#F6F8FC", "#A7BFFC", "#1F2329", 16, "bold"
    return "#FFFFFF", "#C9CDD4", "#1F2329", 14, "regular"


def text_payload(topic: Topic) -> dict[str, Any]:
    fill, border, text_color, font_size, weight = topic_palette(topic)
    del fill, border
    return {
        "text": topic.title[:1024],
        "font_weight": weight,
        "font_size": font_size,
        "horizontal_align": "left",
        "vertical_align": "mid",
        "line_through": topic.deleted,
        "underline": False,
        "italic": False,
        "angle": 0,
        "text_color": text_color,
    }


def board_nodes(workbook: Workbook, token_map: dict[str, str] | None = None) -> list[dict[str, Any]]:
    token_map = token_map or {}
    topics = workbook.topics
    nodes: list[dict[str, Any]] = []

    # Group containers make each text-and-image topic movable as a unit.
    for topic in topics:
        nodes.append(
            {
                "id": topic.group_id,
                "type": "group",
                "x": round(topic.x, 2),
                "y": round(topic.y, 2),
                "width": CARD_WIDTH,
                "height": round(topic.own_height, 2),
                "locked": False,
                "z_index": 1,
            }
        )

    for topic in topics:
        fill, border, _text_color, _font_size, _weight = topic_palette(topic)
        nodes.append(
            {
                "id": topic.shape_id,
                "type": "composite_shape",
                "parent_id": topic.group_id,
                "x": round(topic.x, 2),
                "y": round(topic.y, 2),
                "width": CARD_WIDTH,
                "height": round(topic.card_height, 2),
                "locked": False,
                "z_index": 2,
                "text": text_payload(topic),
                "style": {
                    "fill_color": fill,
                    "fill_opacity": 100,
                    "border_color": border,
                    "border_opacity": 100,
                    "border_width": "narrow" if topic.depth else "medium",
                    "border_style": "solid",
                },
                "composite_shape": {"type": "round_rect"},
            }
        )
        image_y = topic.y + topic.card_height + IMAGE_GAP
        for image_id, image in zip(topic.image_ids, topic.images):
            token = token_map.get(image.path, image.placeholder)
            image_x = topic.x + (CARD_WIDTH - image.display_width) / 2
            nodes.append(
                {
                    "id": image_id,
                    "type": "image",
                    "parent_id": topic.group_id,
                    "x": round(image_x, 2),
                    "y": round(image_y, 2),
                    "width": round(image.display_width, 2),
                    "height": round(image.display_height, 2),
                    "locked": False,
                    "z_index": 3,
                    "image": {"token": token},
                }
            )
            image_y += image.display_height + IMAGE_GAP

    connector_index = 1
    for topic in topics:
        for child in topic.children:
            nodes.append(connector_node(connector_index, topic, child, relationship=False))
            connector_index += 1

    by_source_id = {topic.source_id: topic for topic in topics}
    for relationship in workbook.relationships:
        start = by_source_id.get(str(relationship.get("end1Id", "")))
        end = by_source_id.get(str(relationship.get("end2Id", "")))
        if start and end:
            nodes.append(connector_node(connector_index, start, end, relationship=True))
            connector_index += 1

    return nodes


def connector_node(index: int, start: Topic, end: Topic, relationship: bool) -> dict[str, Any]:
    color = "#FB9841" if relationship else "#AAB6C8"
    return {
        "id": f"c{index:04d}",
        "type": "connector",
        "locked": False,
        "z_index": 0,
        "style": {
            "border_color": color,
            "border_opacity": 100,
            "border_width": "narrow",
            "border_style": "dash" if relationship else "solid",
        },
        "connector": {
            "start": {
                "attached_object": {"id": start.shape_id, "snap_to": "right"},
                "arrow_style": "none",
            },
            "end": {
                "attached_object": {"id": end.shape_id, "snap_to": "left"},
                "arrow_style": "triangle_arrow" if relationship else "none",
            },
            "shape": "curve" if relationship else "right_angled_polyline",
        },
    }


def openapi_document(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"code": 0, "data": {"to": "openapi", "result": {"nodes": nodes}}}


def extract_resources(workbook: Workbook, output_dir: Path) -> None:
    with zipfile.ZipFile(workbook.source) as archive:
        for name in workbook.resources:
            target = output_dir / safe_resource_name(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(name) as source_handle, target.open("wb") as target_handle:
                while True:
                    block = source_handle.read(1024 * 1024)
                    if not block:
                        break
                    target_handle.write(block)


def resource_data_uri(archive: zipfile.ZipFile, path: str) -> str:
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    encoded = base64.b64encode(archive.read(path)).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def preview_svg(workbook: Workbook) -> str:
    topics = workbook.topics
    max_x = max(topic.x + CARD_WIDTH for topic in topics) + CANVAS_MARGIN
    max_y = max(topic.y + topic.own_height for topic in topics) + CANVAS_MARGIN
    lines: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{max_x:.0f}" height="{max_y:.0f}" viewBox="0 0 {max_x:.0f} {max_y:.0f}">',
        f'<rect x="0" y="0" width="{max_x:.0f}" height="{max_y:.0f}" fill="#F7F8FA"/>',
        '<g fill="none" stroke-linecap="round" stroke-linejoin="round">',
    ]

    for topic in topics:
        for child in topic.children:
            x1 = topic.x + CARD_WIDTH
            y1 = topic.center_y
            x2 = child.x
            y2 = child.center_y
            middle = x1 + (x2 - x1) / 2
            lines.append(
                f'<path d="M{x1:.1f},{y1:.1f} H{middle:.1f} V{y2:.1f} H{x2:.1f}" stroke="#AAB6C8" stroke-width="2"/>'
            )

    by_source_id = {topic.source_id: topic for topic in topics}
    for relationship in workbook.relationships:
        start = by_source_id.get(str(relationship.get("end1Id", "")))
        end = by_source_id.get(str(relationship.get("end2Id", "")))
        if start and end:
            lines.append(
                f'<path d="M{start.x + CARD_WIDTH:.1f},{start.center_y:.1f} C{start.x + CARD_WIDTH + 100:.1f},{start.center_y:.1f} {end.x - 100:.1f},{end.center_y:.1f} {end.x:.1f},{end.center_y:.1f}" stroke="#FB9841" stroke-width="2" stroke-dasharray="8 6"/>'
            )
    lines.append("</g>")

    with zipfile.ZipFile(workbook.source) as archive:
        for topic in topics:
            fill, border, text_color, font_size, weight = topic_palette(topic)
            lines.append(
                f'<rect x="{topic.x:.1f}" y="{topic.y:.1f}" width="{CARD_WIDTH:.1f}" height="{topic.card_height:.1f}" rx="14" fill="{fill}" stroke="{border}" stroke-width="{3 if topic.depth == 0 else 2}"/>'
            )
            title_lines = estimated_lines(topic.title, 15 if topic.depth == 0 else 18)
            first_y = topic.y + topic.card_height / 2 - (len(title_lines) - 1) * LINE_HEIGHT / 2
            decoration = ' text-decoration="line-through"' if topic.deleted else ""
            lines.append(
                f'<text x="{topic.x + CARD_PADDING_X:.1f}" y="{first_y:.1f}" fill="{text_color}" font-family="Noto Sans SC, PingFang SC, sans-serif" font-size="{font_size}" font-weight="{weight}"{decoration}>'
            )
            for index, text_line in enumerate(title_lines):
                dy = 0 if index == 0 else LINE_HEIGHT
                lines.append(
                    f'<tspan x="{topic.x + CARD_PADDING_X:.1f}" dy="{dy:.1f}">{html.escape(text_line)}</tspan>'
                )
            lines.append("</text>")
            image_y = topic.y + topic.card_height + IMAGE_GAP
            for image in topic.images:
                image_x = topic.x + (CARD_WIDTH - image.display_width) / 2
                data_uri = resource_data_uri(archive, image.path)
                lines.append(
                    f'<image href="{data_uri}" x="{image_x:.1f}" y="{image_y:.1f}" width="{image.display_width:.1f}" height="{image.display_height:.1f}" preserveAspectRatio="xMidYMid meet"/>'
                )
                lines.append(
                    f'<rect x="{image_x:.1f}" y="{image_y:.1f}" width="{image.display_width:.1f}" height="{image.display_height:.1f}" rx="8" fill="none" stroke="#C9CDD4"/>'
                )
                image_y += image.display_height + IMAGE_GAP
    lines.append("</svg>")
    return "\n".join(lines)


def outline_markdown(workbook: Workbook) -> str:
    lines = [f"# {workbook.title}", ""]
    for topic in workbook.topics:
        indent = "  " * topic.depth
        marker = "~~" if topic.deleted else ""
        lines.append(f"{indent}- {marker}{topic.title}{marker}")
        for image in topic.images:
            lines.append(f"{indent}  - 图片：`{image.path}`")
    return "\n".join(lines) + "\n"


def manifest_payload(workbook: Workbook, nodes: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "source": str(workbook.source),
        "source_sha256": workbook.archive_sha256,
        "archive_size_bytes": workbook.archive_size,
        "title": workbook.title,
        "topic_count": len(workbook.topics),
        "referenced_image_count": len(workbook.used_resources),
        "orphan_image_count": len(workbook.orphan_resources),
        "relationship_count": len(workbook.relationships),
        "board_node_count": len(nodes),
        "used_resources": workbook.used_resources,
        "orphan_resources": workbook.orphan_resources,
        "image_placeholders": {
            image.path: image.placeholder
            for topic in workbook.topics
            for image in topic.images
        },
    }


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build_bundle(source: Path, output_dir: Path) -> Workbook:
    workbook = load_workbook(source)
    prepare_layout(workbook)
    output_dir.mkdir(parents=True, exist_ok=True)
    extract_resources(workbook, output_dir)

    nodes = board_nodes(workbook)
    write_json(output_dir / "manifest.json", manifest_payload(workbook, nodes))
    write_json(output_dir / "board.openapi.template.json", openapi_document(nodes))
    (output_dir / "preview.svg").write_text(preview_svg(workbook), encoding="utf-8")
    (output_dir / "outline.md").write_text(outline_markdown(workbook), encoding="utf-8")
    (output_dir / "migration-report.md").write_text(
        "\n".join(
            [
                f"# {workbook.title}｜迁移报告",
                "",
                f"- 源文件：`{workbook.source}`",
                f"- 源文件大小：{workbook.archive_size / 1024 / 1024:.2f} MB",
                f"- 主题节点：{len(workbook.topics)}",
                f"- 实际引用图片：{len(workbook.used_resources)}",
                f"- 未引用图片：{len(workbook.orphan_resources)}",
                f"- 额外关联线：{len(workbook.relationships)}",
                f"- 预计飞书画板节点：{len(nodes)}",
                "",
                "未引用图片已保存在 `resources/` 并列入 `manifest.json`，默认不写入画板。",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return workbook


def recursively_find_file_token(value: Any) -> str | None:
    if isinstance(value, dict):
        for key in ("file_token", "token"):
            token = value.get(key)
            if isinstance(token, str) and token:
                return token
        for child in value.values():
            found = recursively_find_file_token(child)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = recursively_find_file_token(child)
            if found:
                return found
    return None


def run_json(command: list[str], cwd: Path) -> dict[str, Any]:
    completed = subprocess.run(
        command,
        cwd=cwd,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"命令失败（{completed.returncode}）：{' '.join(command)}\n{completed.stderr or completed.stdout}"
        )
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"命令没有返回 JSON：{' '.join(command)}\n{completed.stdout}") from error


def push_bundle(bundle_dir: Path, doc_id: str, board_token: str, identity: str) -> dict[str, Any]:
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    template = json.loads((bundle_dir / "board.openapi.template.json").read_text(encoding="utf-8"))
    token_file = bundle_dir / "media-tokens.json"
    token_map: dict[str, str] = {}
    if token_file.exists():
        token_map.update(json.loads(token_file.read_text(encoding="utf-8")))

    for resource in manifest["used_resources"]:
        if resource in token_map:
            continue
        response = run_json(
            [
                "lark-cli",
                "docs",
                "+media-upload",
                "--parent-type",
                "whiteboard",
                "--parent-node",
                board_token,
                "--doc-id",
                doc_id,
                "--file",
                resource,
                "--as",
                identity,
                "--json",
            ],
            bundle_dir,
        )
        token = recursively_find_file_token(response)
        if not token:
            raise RuntimeError(f"上传成功响应中未找到 file_token：{resource}")
        token_map[resource] = token
        write_json(token_file, token_map)

    missing = sorted(set(manifest["used_resources"]) - set(token_map))
    if missing:
        raise RuntimeError(f"仍有图片没有上传：{', '.join(missing)}")

    def replace(value: Any) -> Any:
        if isinstance(value, str) and value.startswith("__IMAGE_TOKEN_"):
            for resource, placeholder in manifest["image_placeholders"].items():
                if value == placeholder:
                    return token_map[resource]
            raise RuntimeError(f"未知图片占位符：{value}")
        if isinstance(value, dict):
            return {key: replace(child) for key, child in value.items()}
        if isinstance(value, list):
            return [replace(child) for child in value]
        return value

    final_document = replace(template)
    final_file = bundle_dir / "board.openapi.json"
    write_json(final_file, final_document)
    board_scope = hashlib.sha256(board_token.encode("utf-8")).hexdigest()[:16]
    idempotent = f"xmind-{manifest['source_sha256'][:16]}-{board_scope}"
    response = run_json(
        [
            "lark-cli",
            "whiteboard",
            "+update",
            "--whiteboard-token",
            board_token,
            "--source",
            "@board.openapi.json",
            "--input_format",
            "raw",
            "--idempotent-token",
            idempotent,
            "--as",
            identity,
            "--json",
        ],
        bundle_dir,
    )
    write_json(bundle_dir / "push-result.json", response)
    return response


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="腾讯/XMind → 飞书可编辑画板迁移工具")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="只读解析源文件并生成本地迁移包")
    build.add_argument("source", type=Path)
    build.add_argument("--output", type=Path, required=True)

    push = subparsers.add_parser("push", help="上传迁移包中的图片并写入一个空白飞书画板")
    push.add_argument("bundle", type=Path)
    push.add_argument("--doc-id", required=True)
    push.add_argument("--board-token", required=True)
    push.add_argument("--as", dest="identity", choices=("user", "bot"), default="user")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    if args.command == "build":
        workbook = build_bundle(args.source.expanduser().resolve(), args.output.expanduser().resolve())
        print(
            json.dumps(
                {
                    "ok": True,
                    "output": str(args.output.expanduser().resolve()),
                    "title": workbook.title,
                    "topics": len(workbook.topics),
                    "referenced_images": len(workbook.used_resources),
                    "orphan_images": len(workbook.orphan_resources),
                },
                ensure_ascii=False,
            )
        )
        return 0
    if args.command == "push":
        response = push_bundle(args.bundle.expanduser().resolve(), args.doc_id, args.board_token, args.identity)
        print(json.dumps({"ok": True, "response": response}, ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
