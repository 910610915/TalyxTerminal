---
name: Developer files
description: Projects and shared source documents. Open a project or file, read it, edit it at the version you read, save it.
---

Every editor and caller of a file shares one buffer for it: edits change the buffer, saving writes it to disk.

Usual calls
- Open a folder: developer.projects.open {directory} -> its file tree. How to work in the project: developer.projects.instructions.
- Open a file: developer.documents.open {source:{kind:"file", uri:"file:///D:/work/app.py"}} -> documentId and version; no project needed.
- Read: developer.documents.read {documentId} reads whole lines from line 1 (totalLines, nextCursor); use startLine and lineCount for slices.
- Edit: developer.documents.edit {documentId, expectedVersion, edits:[{startLine, endLine, text}]} using line numbers from the version you read, or content to replace all text. Then developer.documents.save.
- documents.list {} finds unsaved and module documents. Re-read on stale versions. On disk conflicts, documents.read_versions compares buffer, baseline, and disk; pass version and sourceVersion to documents.resolve as expectedVersion and expectedSourceVersion (external or mine; save after mine).
- documents.read_checkpoint lists captured sources (pass sourceKey for text). projects.file_history lists or reads a revisionId; projects.restore_revision restores at the current disk version.
- developer.help lists SDK/extension docs. projects.module_status reads manifest and runtime status. projects.remove takes rootUri (expectedRootUri) and rootIdentity from projects.list; forget keeps the folder, trash moves it to Recycle Bin.
- Show a file: platform.panels.open_target {module:"developer", panelType:"main", objectId:"file:" + file URI}; "folder:" + path opens a folder. platform.workspace.folder {workspaceId} returns the workspace folder.
- For a new TALYX module, read the module doc or call developer.portal.read to inspect templates and entries. projects.create_module accepts optional templateProvider/templateId/author. projects.package_module validates the module, builds its contract via Host, and exports a clean ZIP. Use platform.modules.logs to inspect redacted logs, and platform.modules.install to install for the user.

A save reporting nothing to write means the file already matched. Use a checkpoint when a research run needs a fixed snapshot.
