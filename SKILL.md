---
name: xmind-to-feishu-whiteboard
description: 将腾讯文档导出的思维导图或标准 XMind（.xmind）迁移为飞书文档中的可编辑画板，保留主题层级、文字、图片、分组和连接线，并通过拆分上传绕过整包 20 MB 限制。用户要求把 XMind、腾讯文档思维导图、带图片或大文件思维导图迁移/导入/同步到飞书且仍可编辑，或需要批量复用该迁移流程时使用。
---

# XMind 转飞书可编辑画板

使用 `XMind to Feishu whiteboard skill/scripts/migrator.py` 把 XMind 拆成主题树和独立图片，再重建为飞书画板原生节点。脚本的本地构建仅依赖 Python 标准库；写入飞书时调用 `lark-cli`，不会接触或保存 OAuth 凭据。

## 安全边界

- 始终只读源 `.xmind`，不要覆盖、移动、重命名或删除源文件。
- 每个源文件使用独立的输出目录和新建空白画板，避免混入旧节点。
- 用户给出现有画板时，先查询 raw 节点；除非画板为空或用户明确授权追加/覆盖，否则不要写入。
- 不默认上传未被当前主题引用的历史图片；仅将其保存在本地迁移包并报告数量。
- 保留 `media-tokens.json` 和 `push-result.json`。重试同一迁移时复用原输出目录，以保持断点续传和幂等性。
- 不使用 `--overwrite` 更新画板，除非用户明确要求替换现有内容，并在操作前确认目标 token。

## 前置检查

1. 确认源文件存在，扩展名为 `.xmind`，且是有效 ZIP/XMind 包。
2. 将本 `SKILL.md` 所在目录记为 `SKILL_ROOT`，脚本路径为 `SKILL_ROOT/XMind to Feishu whiteboard skill/scripts/migrator.py`。
3. 只做本地构建时仅需 Python 3；写入飞书时还需 `lark-cli`。
4. 执行任何飞书命令前，使用与当前 CLI 版本匹配的内置指引：

```bash
lark-cli skills read lark-shared
lark-cli skills read lark-doc
lark-cli skills read lark-doc references/lark-doc-create.md
lark-cli skills read lark-doc references/lark-doc-xml.md
lark-cli skills read lark-whiteboard
```

按照这些指引完成授权，不自行简化设备授权流程。至少检查以下权限：

```bash
lark-cli auth status --json --verify
lark-cli auth check \
  --scope 'docx:document:create docs:document.media:upload board:whiteboard:node:create board:whiteboard:node:read' \
  --json
```

## 工作流

### 1. 构建本地迁移包

使用与任务唯一对应的输出目录：

```bash
python3 "$SKILL_ROOT/XMind to Feishu whiteboard skill/scripts/migrator.py" build \
  "/absolute/path/source.xmind" \
  --output "/absolute/path/migration-output/task-name"
```

读取输出目录中的 `manifest.json` 和 `migration-report.md`，核对：

- `topic_count`
- `referenced_image_count`
- `orphan_image_count`
- `board_node_count`
- 源文件 SHA256

检查 `preview.svg` 的布局。主题过多时重点检查根节点、最长分支、图片节点和额外关联线。

### 2. 准备空白飞书画板

默认新建一个飞书文档，并在创建时插入空白画板。标题来自 `manifest.json`；传入标题前按飞书 XML 指引处理文本。

```bash
lark-cli docs +create \
  --title "导图标题" \
  --content '<p>由 XMind 可编辑迁移工具生成。</p><whiteboard type="blank"></whiteboard>' \
  --as user --json
```

从响应中提取：

- `data.document.document_id`：文档 ID
- `data.document.url`：最终交付链接
- `data.document.new_blocks` 中 `block_type == "whiteboard"` 的 `block_token`：画板 token

如果用户指定已有文档但没有画板，按照 `lark-doc` 的最新更新指引追加 `<whiteboard type="blank"></whiteboard>`，不要猜测 block token。

### 3. 上传图片并写入节点

只向刚创建或已确认空白的画板执行：

```bash
python3 "$SKILL_ROOT/XMind to Feishu whiteboard skill/scripts/migrator.py" push \
  "/absolute/path/migration-output/task-name" \
  --doc-id "DOCX_TOKEN" \
  --board-token "WHITEBOARD_TOKEN" \
  --as user
```

`push` 会逐张上传实际引用的图片；单张大于 20 MB 时由 `lark-cli` 自动分片。每张成功后的 token 会立即写入 `media-tokens.json`，中断后用同一命令继续。

如果写入失败，先查询远端 raw 节点确认是否已部分创建，再决定重试。不要删除画板或改用新的幂等 token 来盲目重跑。

### 4. 远端核验

写入成功后导出远端图片和原始节点：

```bash
lark-cli whiteboard +query \
  --whiteboard-token "WHITEBOARD_TOKEN" \
  --output_as image \
  --output "/absolute/path/migration-output/task-name/remote-preview.png" \
  --overwrite --as user

lark-cli whiteboard +query \
  --whiteboard-token "WHITEBOARD_TOKEN" \
  --output_as raw \
  --output "/absolute/path/migration-output/task-name/remote-nodes.json" \
  --overwrite --as user
```

视觉检查 `remote-preview.png`，并验证：

- 远端节点总数等于 `manifest.json` 的 `board_node_count`。
- 图片节点数等于 `referenced_image_count`，且每个图片 token 非空。
- `board.openapi.json` 不再包含 `__IMAGE_TOKEN_` 占位符。
- 无明显重叠、断线、图片缺失或布局崩坏。

飞书 CLI 可能把 JPEG 内容写成 `.png` 文件名；只要文件可正常打开，这不构成失败。

## 结果交付

向用户提供：

- 飞书文档链接
- 主题、图片、分组、连接线和总节点数
- 未引用图片数量及未上传原因
- 远端预览与迁移报告的本地路径
- 是否通过远端视觉检查

不要声称“完全同步”：这是一次可重复执行的迁移。源 XMind 后续发生变化时，需要用新的输出目录和空白画板重新迁移。
