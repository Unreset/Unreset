# Contributing to Unreset adapters · 参与适配器社区

[Source index](adapters/README.md) · [七端源码](adapters/README.zh-CN.md) · [Developer guide](developer/README.md) · [开发指南](developer/README.zh-CN.md)

### Contributor reward

Add an adapter for a new client or fix a major compatibility issue caused by a client update. Once we review and merge your PR, you’ll receive a free Unreset V1 personal license if you haven’t purchased one. If you’ve already purchased one, you’ll receive an equivalent cash reward instead. You can claim your reward right away, even if the integration hasn’t shipped in the installer yet.

A major issue breaks or seriously disrupts a core workflow. Examples include a client that can no longer connect, recall memories or save new ones after an update. We welcome smaller fixes too, but they don’t qualify for this reward.

Email [support@unreset.app](mailto:support@unreset.app) with the merged PR link and your GitHub username. We’ll confirm authorship and arrange delivery privately. Keep your email address and license key out of public issues and PRs.

### Report a client update that broke something

1. Search existing issues. Include the client version, OS, adapter revision and the last version that worked if known.
2. Reproduce with invented names, an empty test role and a short example. Say what you expected and what happened.
3. Share the minimum redacted error. Remove private paths, account identifiers, screenshots of conversations, access tokens, license keys, cookies and profile files. For sensitive reports use [private support](mailto:support@unreset.app).

### Propose a change

- Fix a host by changing the smallest relevant part of `adapters/<host>/`. Preserve unrelated registrations and user choices. New clients go under `adapters/community/<client>/` with an identifiable maintainer and a short guide.
- Include a failing example or regression test. From the root run `python -IB developer/tests/check.py`. Node.js 20+ exercises the DSH case. Use synthetic input. Never give CI personal credentials.
- For a new integration document which data leaves the device, storage locations, permissions, setup, rollback and host versions. Label mock checks, tests on a real host and untested features separately. A mock-only submission is welcome.
- Contributions to the Apache-licensed directories are made under Apache-2.0 unless explicitly agreed otherwise. Submit only work you can share. Preserve attribution, identify modifications and document any external source, version and license. Keep product binaries, copied vendor applications and private prompts out of the patch.

Community maintainers look after their integrations. A merged patch does not automatically enter the installer. Inclusion in a customer release has a separate compatibility check.

### 中文

#### 社区贡献奖励

为新客户端开发适配器，或修复客户端升级造成的重大兼容问题，PR 经审核合并后即可领取奖励。尚未购买 Unreset V1 个人版的贡献者可免费获得一份个人版授权。已购买的贡献者可获得等额现金奖励。无需等到适配器随安装包发布。

重大兼容问题会导致核心功能失效或严重受阻，例如客户端升级后无法接入、无法召回记忆或无法保存新记忆。普通小修也欢迎提交，但不在奖励范围内。

请把已合并的 PR 链接和 GitHub 用户名发到 [support@unreset.app](mailto:support@unreset.app)。我们会核对贡献者身份，私下发放奖励。请在邮件中沟通领取信息，保护好个人邮箱和激活码。

#### 如何参与

**报错**　先搜索已有 Issue，写明操作系统、宿主版本、适配器版本、最后可用版本和最小复现。使用虚构人物和空测试角色。只附脱敏错误摘要。私密问题请发[支持邮箱](mailto:support@unreset.app)。

**提交兼容性修复**　在 `adapters/<host>/` 改动受影响的文件，保留其他工具的注册和用户设置。补一个可复现原问题的用例，在根目录运行 `python -IB developer/tests/check.py`。请区分模拟结果、真实客户端结果和未验证项。

**贡献新客户端**　放到 `adapters/community/<client>/`。说明维护者、兼容版本、权限、数据去向、安装和移除方式。可以只提交模拟测试结果。社区维护者负责自己的接入，合入仓库和纳入官方安装包分开处理。

**授权与隐私**　按对应目录的 Apache-2.0 条款贡献自己有权分享的内容。引用外部项目时写明来源、版本、许可和改动，保留应有署名。请勿提交个人聊天、密钥、许可码、用户目录、运行日志、浏览器配置、商业核心文件或厂商应用副本。
