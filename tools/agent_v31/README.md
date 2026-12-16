# Agent 技能归档

以下资料仅供开发参考。客户端使用 modules/agent/backend/stock422 中的实现。

- [原版技能](library/vibe/) 来自 [HKUDS/Vibe-Trading](https://github.com/HKUDS/Vibe-Trading/tree/0acef795cc3aa51c3248ead04e9de6ea74f20755/agent/src/skills)，锁定 0acef795cc3aa51c3248ead04e9de6ea74f20755，86 份 SKILL.md 连同参考资料、31 个 Python 文件共 417 份。另存 [31 个团队配置](library/presets/) 和 [MIT 许可](library/LICENSE.vibe)。归档时逐文件比较 Git blob，后续用 [SHA-256 清单](library/manifest.json) 验证。归档的是技能目录和团队配置，未包含对方后端及运行环境。
- [本地 11 项](library/talyx/) 为 TALYX agent-confirm30 的 V2 快照。SkillsService 从两个目录读出 97 个唯一名称。归档目录不加入默认搜索路径。不要自动运行下载的脚本。
- [匹配清单](library/map.psv) 记录适配范围、依赖和评估状态。
- [校验清单](library/manifest.json) 保存来源版本和每个归档文件的 SHA-256。
