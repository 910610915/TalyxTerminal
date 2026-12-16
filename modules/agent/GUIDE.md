---
name: Agent
description: TALYX's own AI. Web search, and the files, skills, instructions and knowledge folders its chats use.
---

- Manage chats with agent.chat {operation:{op:"list"}}. Use read for cards and turns, fork at an itemId, export to workspace Markdown, and revert with conversationId, turnId and direction ("undo" or "redo"). child_read and child_stop take conversationId and childRunId.
- Use agent.bot {operation:{op:"list"}} for groups, bots, settings and run costs by currency. inspect takes an id; read takes a thread id. Create, patch (including experimental experienceMode off/ask/auto and experienceFolder), send, manage routines, and run experience_read / experience_consolidate / experience_rollback through the same action.
- External signals: list channels via platform.signals.channels, subscribe routines to source "platform.signals.events" (optional params {channelId}), read records via platform.signals.read (order "asc"|"desc", afterSeq/beforeSeq, single seq, payloadOffset/nextPayloadOffset for >14k-char payloads), inspect audit logs via platform.signals.log, and run dry-run checks via platform.signals.test (never writes records). Channel edits, secret rotation, record clearing, and platform.signals.simulate are user-only in Settings › External signals.
- Use agent.configure {operation:{op:"read"}} for models, connections, defaults, page/read_instructions, knowledge folders, memory_list revisions, and read_usage. Credentials are entered by the user. Oversized results return a file.path JSON snapshot kept >= 24h.
- Search the web or read one page: agent.search_web {mode:"search", query} or {mode:"page", url}.
- In TALYX's own chat, file tools see /workspace/, /knowledge/<id>/, /skills/workspace/, and /skills/global/. For a physical workspace path use platform.workspace.folder {workspaceId}.
- For pasted/attached text tables, use run_python with stdin_source (sys.stdin). Supplying code alone runs a one-off calculation without saving.
- Workspace instructions live at /workspace/AGENTS.md; change them only when asked.
- New skill: read the skills doc first. Show a file to the user: see the Developer guide.
