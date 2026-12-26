# Unreset 的七个客户端适配器

Windows x64、Apple 芯片 macOS 与 Linux x64 自托管 · Unreset 1.2.1

[各端整理方式与使用条件](../FEATURES.zh-CN.md) · [English](README.md) · [开发指南](../developer/README.zh-CN.md) · [接口说明](../developer/ADAPTER_SPEC.md) · [贡献指南](../CONTRIBUTING.md)

想修某个客户端，就从下面对应的入口开始。想接第八个客户端，先用[最小模板](../developer/template/adapter.py)把一条虚构记忆送进回答前的上下文，再把示例事件替换成客户端自己的回调。

| 客户端 | 这里能改什么 | 入口 |
|---|---|---|
| [Codex](codex/README.md) | MCP、原生钩子、桌面提示、上下文采样、原文分支与用量记录 | [entry.py](codex/entry.py) |
| [Claude Code](claude-code/README.md) | 工具调用、原文分支、压缩前后通知和状态栏 | [entry.py](claude-code/entry.py) · [idle.py](claude-code/idle.py) |
| [DeepSeek Harness](dsh/README.md) | Cordis 注册、消息来源、工具转发和原生压缩回调 | [plugin.mjs](dsh/plugin.mjs) · [idle.mjs](dsh/idle.mjs) |
| [Antigravity](antigravity/README.md) | 桌面日志、上下文、原生工具授权事件、ACP 消息和回执显示 | [antigravity_host.py](antigravity/antigravity_host.py) |
| [Hermes](hermes/README.md) | 插件注册、会话回调、宿主改动、配置、安装与启动 | [provider/host_events.py](hermes/provider/host_events.py) |
| [Gemini App](gemini-app/README.md) | 本地服务、角色绑定、OAuth 发现和共用 Local Shell MCP | [transport.py](gemini-app/transport.py) |
| [Gemini Web CLI](gemini-web-cli/README.md) | 浏览器会话、共用 MCP 连接、原文读取、命令行与回调 | [bridge/features/native_review.py](gemini-web-cli/bridge/features/native_review.py) |

## Windows 和 Mac

七个客户端共用一套目录。按 [Windows x64](FILES.csv) 或 [Apple 芯片 Mac](FILES.macos.csv) 清单查找产品文件，`public_path` 指向可修改的源码，`product_path` 是它在发行包中的位置。两端字节相同的文件共用一份。每个客户端的 `macos/` 目录只放 Mac 版有差异的文件，部分仅换行符不同。

例如，两个平台共用 Gemini Web CLI 的[原文核对](gemini-web-cli/bridge/features/native_review_source.py)，而启动与进程管理分别在 [Windows](gemini-web-cli/service.py) 和 [Mac](gemini-web-cli/macos/service.py) 实现。Mac 的离线依赖随产品提供。

在仓库根目录运行 `python -IB developer/tests/check_maps.py` 核对两份清单。提交修复时请注明验证过的平台和客户端版本。

## 离线试用

在仓库根目录运行。需要 Python 3.11 或更新版本，DeepSeek Harness 的测试还需要 Node.js 20 或更新版本。

```sh
python -IB developer/template/adapter.py --mode auto "哪天发版？"
python -IB developer/tests/check.py
```

离线测试只用虚构数据，无需购买或登录。完整接入需要对应客户端、Unreset 商业运行时与配套资源。查看[公开范围](SCOPE.md)、[逐文件清单](FILES.csv)和[第三方署名](THIRD_PARTY.md)。自研适配代码按 [Apache-2.0](LICENSE) 发布，第三方文件沿用各自许可。

[社区适配器](community/README.md) · [交给 AI 接入](../developer/AI_HANDOFF.md)
