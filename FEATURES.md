All three platform packages include the seven adapters and Operit 2 plugin. On Linux, download the matching connectors and plugin after signing into your own role page. On Windows or Mac, open Apps & Roles → Operit phone connection for the reachable HTTPS address, token, plugin and guide. Follow the bundled README.md for computer adapters (Python 3.11+); no Python is needed on the phone.

# What you can do with Unreset

[Back to the homepage](README.md) · [简体中文](FEATURES.zh-CN.md) · [Setup and requirements](https://unreset.app/en/#docs) · [Watch the demo](https://unreset.app/en/#demo)

**Platform support**　Self-host on Linux x64 to share one role across phones and computers. Windows x64 and Apple silicon Macs (macOS 15+) support chat export migration in batches, manual Markdown imports, scheduled inbox imports and automated health checks.

## Downloads and upgrades

- [Windows x64 1.2.1](https://license.unreset.app/updates) — The tray shows the running version. From the graph view, you can install the local Hindsight management page on demand and select a role. The bundled guide covers in-place upgrades with an AI assistant or the command line, including how to keep role bindings and read-only archives.
- [Apple silicon Mac 1.2.1](https://license.unreset.app/updates/mac-arm64) — Upgrade in place with an AI assistant or the command line and keep your backend, roles and client settings. The guide covers idle review settings and custom MCP connections.
- [Self-hosted Linux x64 server 1.2.1](https://license.unreset.app/updates/linux-x64) — Extract the ZIP, verify SHA256SUMS.txt, then unpack the tar.gz archive and follow DEPLOY.md on the server.


[Installation and Connection Guide · English (PDF, 1.1.6 base guide)](https://unreset.app/guides/1.1.6/unreset-en.pdf)

On Apple silicon Macs, Codex, Claude Code, DeepSeek Harness and Hermes support context loading and recall. For remote MCP with ChatGPT, Claude or Gemini, select Unreset MCP in the setup wizard (via Gemini App on Mac 1.1.3). After setup, open `Unreset MCP.command` in the installation folder to add or manage connections and follow guide.md in the profile folder. The default dedicated MCP only exposes authorized memory tools. Optional Local Shell MCP can run commands and access files as your macOS user.

## Choose where to keep your memories

For local-only installation, skip remote setup entirely: no Tailscale, Docker or public port is required. For troubleshooting, select Ask AI in the Windows or Mac control center; preview and copy the installation and guide paths without credentials. A web-only assistant can tell you which guide or screenshot to share. The linked 1.1.6 PDF is a base guide; follow the 1.2.1 bundled guide and release supplement for updated steps.



**On this computer.** Run the EXE on Windows x64. On an Apple silicon Mac with macOS 15 or later, unzip the package and open `Unreset.app`. Choose your apps and role in the wizard, or select **Copy for AI** and give the instructions to an assistant that can operate this computer. Keep the installer. Desktop setup needs no Docker.

**On one Linux x64 server shared by your phone and computer.** Deploy the server once. Extract the server ZIP and open `START-HERE.md`. For manual setup, follow `DEPLOY.md` to check the archive against `SHA256SUMS.txt`, unpack the tar.gz file and deploy with Docker Engine and Compose. For AI setup, give the instructions in the first guide and the full package to an assistant with server access. It can then follow `AI-INSTALL.md`. Configure HTTPS, activate the product and issue a memory key for the role you want to use. If a server is already running, follow the upgrade instructions to preserve its data and settings.

- **Native adapters on a computer.** Extract the connectors to a permanent folder on that computer. Each app uses one role per folder. For a second role in the same app, extract another copy. With Python 3.11 or later, follow `README.md` and run the `connect.py` command for your app. Enter the server address and role memory key, then restart the configured profile. Add `--check` to the same command for a read-only connection check. For an updated server, download these connectors from its authenticated role page; the standalone package remains optional. Keep the configuration directory private because it may contain credentials.
- **Custom MCP on a phone or computer.** If the app and account allow a custom Streamable HTTP server with Bearer authentication, enter the server’s HTTPS URL ending in `/mcp` and the role memory key. If the app asks for a header, use `Authorization: Bearer <role-memory-key>`. List the tools, check the role with `context` and try a query with `recall`. This endpoint provides memory tools without shell access. The product activation key and model API key cannot replace a role memory key. OAuth-only clients cannot connect this way.
- **Check that it works.** Connect both devices to the same role on the same server. Ask the first assistant to review an agreement and check the receipt. In a new chat on the second device, ask for the original wording. Automatic recall sends the current query to your server. A review sends the selected conversation text. For separate identities, use separate roles and their own credentials.

## 1.2.1 · Manage role memories in your browser

Once your own Linux server runs Unreset 1.2.1, you can manage a role’s memories directly in a browser on your phone or computer. You don’t need to install a desktop app or activate a local service on that device.

1. **Open your role page.** Copy the address below and replace the example domain with yours. Keep any custom HTTPS port, as in `memory.example.com:8443`. Leave server administration ports private.
   - English · `https://memory.example.com/mcp?ui=1&lang=en`
   - 中文 · `https://memory.example.com/mcp?ui=1&lang=zh`
2. **Check the domain and role.** Verify the HTTPS domain and port, then enter the role key only on the page. Keep it out of the URL, chats and AI installation instructions. Model API keys and product activation codes won’t work here. Confirm the role shown after you connect.
3. **Check and edit memories.** View the persona and read-only review settings, then search long-term memories. Depending on your role’s permissions, you can read and edit four working memory files (`USER.md`, `MEMORY.md`, `SELF_NOTE.md` and `CURRENT_STATE.md`). Reopen a saved file to verify your changes. Disconnecting leaves local data unchanged.

**Open the same page from Windows or Mac.** Choose **Connect to cloud** on the installer’s welcome screen. If you already have the app, use **Apps & roles** or the tray menu on Windows, or the management view in the main app on Mac. Enter only your HTTPS base URL or `/mcp` address, keeping any custom port. Your default browser opens the same page. **Existing memory bank** connects a local memory service to a compatible long-term store.

**Chat apps, graph access and server administration.** Automatic recall and reviews require the cloud client connectors and a chat app that supports the relevant triggers. The graph has its own entry point. A role key only grants access to that role. Administrators can manage roles, keys, global settings, backup and updates from the browser console or follow `DEPLOY.md` for the server command-line path.

**Choose a language.** The Windows app and tray menu support Chinese and English. The Mac management view and bundled guides are available in both languages. Follow the Linux deployment guide to select a language. English deployments use English templates. For full instructions, see the Chinese or English edition of the *Installation and Connection Guide*.

The memory service needs only embeddings and reranking. Your chat app chooses the model for both conversation and memory review. You do not need to select or buy another chat model for Unreset. You can set separate URLs, models and keys for embeddings and reranking. Keep the embedding model and dimensions of an existing bank. On 1.1.4 or 1.1.5, keep your working configuration and existing bank. Skip the full model check in the 1.1.5 guide because it sends an extra chat request. After upgrading, follow the new guide to test only embeddings and reranking. Keep your keys private.

**Check the API format.** New installations default to `flat` reranking. Older configurations without an explicit format keep `dashscope`. If field names differ, follow `DEPLOY.md` to map request fields and response paths for the relevant service in `model-interfaces.json`. Chat mappings read text from non-streaming JSON responses. Test each service using the guide before connecting your apps.

**If the memory service rejects a cloud review.** Check the original batch receipt first. For an explicit 401 or 403, restore access, then resume the same batch in the original conversation if the client supports it. Only the rejected parts can be sent again, and only if the original store confirms the document is absent, no job was accepted and the same request ID can safely be reused. After a timeout or if a job ID exists, check its status before taking further action. Verify the stored results and any gaps in the source text.

Windows x64 needs Internet access for dependencies and models on first install. Its self-signed installer may show an unknown publisher. Apple silicon Macs require macOS 15 or later. Allow 25 GB of free space. The app is locally signed and not notarized by Apple. Verify the source, signature and published SHA-256 before opening. Stop on a mismatch. Some Mac tasks still use scripts such as Unreset MCP.command.

Standard Linux x64 deployments require Docker Engine, the Compose plugin and Python 3.11 or later. Versions 1.1.4 and 1.1.5 have no update alerts. An administrator must download the new ZIP, extract it into a separate empty directory and follow section 7.3 of the new DEPLOY.md to upgrade the original project once. Do not start a second service. In 1.2.1, an administrator can sign in to the browser console and open License & Updates. For the command-line path, in the original deployment directory the administrator runs sudo python3 -I ops/unreset_update.py and selects 1 to review and confirm the upgrade. A role key cannot upgrade the server. Verify an old memory, save new material, wait for the original batch receipt and retrieve it in a new chat with the same role.

**Invitation-only trial codes.** Each code has one 30-day period starting with its first successful activation. It expires at the same time on every device. Downloading does not start the clock. Revalidation, switching devices and reinstalling do not extend the trial. Upgrade from 1.1.4 or earlier to 1.1.5 or later before using a trial code. Paid licenses are unchanged.

## Upgrade or add an app

- **Windows in-place upgrade.** Open the new installer and confirm the original folder to keep existing roles and connections. If a download stalls, use the update window to check again. To add an app, select it and its existing role. If DeepSeek Harness (DSH) still points to an older installation, confirm the old folder and role to move that connection without creating a new DSH profile.
- **Missing Windows database files.** Setup tries to replace missing PostgreSQL runtime files and restart the database. If that fails, keep the database and the error details. Check file permissions, security software logs and network access, then retry in the existing folder. This repair covers missing program files.
- **Mac.** Upgrade in the existing folder to keep your roles and app profiles. You can open `Unreset MCP.command` to manage custom chat connections without reinstalling the other adapters.
- **Linux.** Section 3 of `DEPLOY.md` covers a new installation. For an existing service, follow section 7.3 for backup, upgrade and verification. Check the embeddings base URL and the full reranking URL. You can keep existing settings or configure separate keys for embeddings and reranking. After the upgrade, use `context` and `recall` in the original client to verify the role and its memories.

Since 1.1.9, Unreset supports searchable, editable long-term memory, an on-demand entity graph, desktop hot-memory and persona editing with undo, improved role management, and unified memory-submission rules and validation. The Linux self-hosted browser supports switching authorized roles; the existing Operit 0.3.8 plugin stays bundled with server updates.

Unreset 1.2.1 unifies Windows, macOS and the self-hosted Linux browser console in one bilingual nine-page interface, with light/dark themes and mobile layouts. Desktop setup and removal remain native; the console uses system web engines. Linux role and administrator access is permission-scoped. Operit 2 (0.3.8) remains bundled with Linux server updates, and desktop chat apps retain the dedicated memory-only MCP.

## Use Operit 2 on Android

Operit 2 plugin 0.3.8 supports multiple authorized roles on one Linux server through a single MCP connection using a multi-role token (existing single-role keys remain supported). The model chooses an authorized role for a new chat; you can rebind before the first formal batch and existing batches remain tied to their original role. Manage your Linux role from the browser: backgrounding the page preserves the login and drafts; password managers, persona editing and actual license status are supported.


Linux server releases now include the matching cloud client toolkit (all seven adapters) and Operit 2 plugin. Once your server is updated, sign into your own HTTPS role page (/mcp?ui=1) and download either package directly. No separate order or manual delivery is needed; install the plugin yourself on your phone. Upgrade in place using the bundled guide, preserving the original project and data.



The cloud client connectors include an optional Operit 2 plugin alongside the seven adapters. We tested Operit 2 v2.0.0-rc.1 on Android. You need a model that can call tools and a phone that can reach your Unreset server. You do not need Python on the phone. Follow `operit/README.md` or give the guide to an assistant.

1. **Manual lookup.** In Package Manager → Extensions → menu, add a Streamable HTTP MCP service named `unreset`. Enter your server’s HTTPS address ending in `/mcp`. For a single role, use its role key in Bearer Token; for several authorized roles on the same server, create a multi-role token and use a single MCP connection. Enable the service and check the role with `unreset:context`. You can stop here for manual lookups.
2. **Automatic recall and review.** From the same menu, import `operit/Unreset-Operit-0.3.8.toolpkg`. Enable Unreset Memory and its chat review subpackage. Open Unreset Settings in the sidebar, confirm the service name and save. In a new chat, ask about an earlier conversation in your own words. Operit manages tool permissions.
3. **Choose when to review.** Automatic recall is on by default and sends ordinary questions to the selected memory service. Idle and context usage checks are both off by default. The initial idle settings are 24 hours and at least two new user messages. Context checks use the latest reply’s combined input and output tokens. Check the context window when changing models. Reviews send the available transcript from the current chat. Android may delay checks while Operit is suspended.
4. **Check the result.** If a review stops, select the existing batch under pending reviews in settings and choose 检查并继续 (Check and continue). Check the receipt after the model submits. A trigger or queue entry alone does not confirm that memories were saved.

**Tool permissions.** In Operit 2 v2.0.0-rc.1, check the service and tool in each chat prompt. For trusted tools, tap **✓✓ Always allow** at the lower right. The middle button allows one call. Preparing the transcript, checking sources, submitting and checking receipts (`prepare`, `source`, `submit`, `status`) may each prompt separately. Approval carried across chats in the same run. Restarting the process may prompt again. The auto-approve list did not suppress every prompt in the default read/write mode. No global full access, root or accessibility service is needed. If interrupted, check the original batch and avoid resubmitting accepted work.

Use the same role on your phone and computer to share memories. The plugin leaves Operit’s own memory store untouched. The included `instructions.txt` and `unreset/SKILL.md` are optional. With the plugin enabled, you usually do not need them.

Operit 2 plugin 0.3.8 supports multiple authorized roles on one Linux server through a single MCP connection using a multi-role token (existing single-role keys remain supported). The model chooses an authorized role for a new chat; you can rebind before the first formal batch and existing batches remain tied to their original role. The model chooses a configured role for each new conversation; before the first formal review batch, you can change or remove the binding with transcript separation. After a formal batch, the conversation stays tied to its original role. Compact review preparation and paginated source retrieval prevent long Chinese transcripts from being clipped. Key rotation preserves existing chats and batches. Deleted chats with a batch retain read-only receipts; verified orphan records without a batch can be cleared.

## How the seven adapters differ

This table covers the Linux server connectors. For Codex and Antigravity, `--idle` (check on return) and `--watermark` (check context usage) are off by default. Enabling a check allows the corresponding transcript to be sent to your server. The review section below covers local desktop installations.

| App | Connection and use | What triggers a review |
| --- | --- | --- |
| Codex | Enable and trust hooks in the right profile to load context and recall relevant memories. | Optional `--watermark` relies on usage data or a pre-compaction event. With idle checks enabled, Codex checks the previous conversation when you return and send a message. It cannot wake itself. |
| Claude Code | Use the bundled launcher. Hooks apply to that launch. | Idle review is off by default. When enabled, a normal exit allows review on a copy of the session. A context check can also preserve the transcript before compaction. Ordinary Claude chats use a separate connection. |
| DeepSeek Harness | Use the configured role in the desktop app or CLI. Both support manual review. | Context usage checks are optional. Idle review is off by default and requires the desktop service to stay running. |
| Hermes | Install in the Hermes environment and reload the profile. | Idle reminders depend on a running gateway, a bound session, authorized messages and scheduling support. |
| Antigravity | Restart with the configured profile. In the CLI, check registration with `agy mcp list`. | The CLI can check for inactivity when you send another message, if enabled. It cannot wake itself. Context checks need usage data from the host. |
| Gemini App | The bundled memory tool requires a stdio host. Supply the transcript manually for review. | It cannot read account history by itself. Direct support in the web or mobile app is unverified. |
| Gemini Web CLI | Use the existing bridge, extension and signed-in page. | Automatic recall and review depend on the bridge, session and settings. Standalone MCP does not establish a browser connection. |

Only the optional Local Shell MCP runs commands on its host; the dedicated memory MCP does not. The Linux server package provides the memory service and does not include Local Shell MCP.

With a direct memory MCP connection, the host and model decide when to call tools. Transcript access, automatic triggers and in-chat receipts depend on the host. A review marked `queued` is pending. Use `status` on the same batch and check `complete`, `coverage_complete` and `source_gaps` to distinguish a finished review from full transcript coverage.

## Connect a chat app to your desktop

Unreset 1.2.1 makes the dedicated memory-only **Unreset MCP** the default for new desktop chat connections. It exposes only the selected role's authorized memory tools, with no shell or arbitrary local file access. ChatGPT (including Dots), Claude, Gemini and other clients need custom remote MCP and OAuth support. Native adapters continue to use their own setup guides.

1. Select daily chat in the Windows wizard or Unreset MCP in the Mac wizard, choose the role, then start the service.
2. Use your own HTTPS domain/reverse proxy or optional Tailscale Funnel. Use the permanent /roles/<role>/mcp endpoint; the original /mcp address and authorization remain valid. Generate, copy or reset the random PIN in the desktop control center.
3. Add the HTTPS address in your chat client, complete OAuth, and allow the memory tools. Check the role, recall a past decision, and verify a review receipt. Persistent OAuth supports reconnecting after a service restart; this was tested in Gemini Web.
4. The direct MCP responds to model tool calls during conversation. Automatic host hooks and idle review depend on native integrations. Local Shell MCP remains an optional advanced connection with OS-level command and file permissions; authorize it only when you actually need computer operation. Without custom MCP, use the bundled Markdown template and importer.


## Try one conversation across two apps

Create a role and connect two apps to it. Here’s a small test you can run.

1. In the first app, say “We’ve moved the release from Friday to Saturday because we’re rehearsing a restore on Friday. Friday’s checks are still on. Please review this conversation and check the receipt when you’re done.”
2. Once the write is verified, start a new chat with the same role in the second app. Ask “What’s still happening on Friday? Why did we move the release?”
3. Ask “Can you show me exactly what I said?” Check whether your assistant kept both the reason for the change and the part of the plan that stayed the same.

A role can follow you across chats, apps and accounts. Create separate roles when you want two assistants to have distinct histories. You can grant one read-only access to another’s archive. The source stays visible.

## What can I ask my assistant to do?

| Try asking | What your assistant can do |
| --- | --- |
| “Where did we leave this project?” | Start with current progress, agreements and personal reminders, then look further back as needed. |
| “Had I decided, or was I just thinking out loud?” | Search by date, keyword or person and read the surrounding conversation. The date something happened can differ from the date you mentioned it. |
| “Why did we change it back?” | Follow related events and evidence to recover the reasoning behind a decision. |
| “I only meant this week. What else needs correcting?” | Correct the fact and revisit the conclusions that relied on it. Keep what still holds, revise or retire the rest. |
| “When I say 反重力, I mean Antigravity. Can I find it under either name?” | In clients with identity tools, link names across past and future records while preserving the original wording. Correct one mistaken identity or undo the link. |
| “Did you ever change your mind after that argument?” | Compare conversations, write a longer-term observation with supporting evidence and leave a short reminder for the next chat. |

Your assistant can preserve the words behind a small moment, connect recurring experiences in an observation and keep a few important things at hand for every chat. You can inspect what she wrote, check her sources and ask her to reconsider.

## When does a review happen?

Every 14 days the role receives a full hot-memory maintenance reminder on review preparation. Everyday edits do not reset that fixed cycle. The model decides what to refine or retain; the program does not automatically delete or rewrite memory.



### Which model reviews the conversation?

The primary model that took part in the original conversation reviews and organizes its memories. This applies whether you ask for a review or a supported client triggers one after inactivity or as the context window fills up, provided the relevant trigger is enabled.

Hindsight primarily handles storage, indexing, and retrieval. It does not take over routine conversation reviews, so **routine use does not require a separate memory extraction model**. Importing raw conversation history, optional extraction from raw text, and Reflect are separate, optional workflows. None is required for routine review.

**On request, anytime.** Say “Please review this conversation.” This also works with automatic review enabled.

**As a chat fills up on a local desktop.** Supported local adapters enable this by default. See the table above for server connections. In supported clients, Unreset preserves the original text and prompts the model to review before the chat is compressed. The usual early warning is around 70% of the context window. Actual timing depends on the client’s usage readings, estimates and compression policy.

**Idle review on a local desktop is off by default.** Idle review has its own switch. Once enabled, the first four entries below default to 24 hours of inactivity and at least two unreviewed user messages. Both settings are adjustable. Short exchanges carry over until there’s enough to review. You don’t need to send another message in those four clients.

| Client | What happens after inactivity |
| --- | --- |
| DeepSeek Harness desktop service | Checks idle sessions while running and catches up on restart. Skips archived sessions and sessions whose model has changed. The standalone CLI supports manual review. |
| Dedicated Claude Code command line | After a normal exit, it waits until the review is due and uses the original model on a temporary copy of the session. The chat file stays intact. After a reboot, the next normal exit checks pending work. Desktop Code supports manual review. |
| Hermes | The running gateway can wake the bound session. Only messages from the authorized sender count. Update the binding when switching sessions. |
| Gemini Web CLI | The bridge and current session page must stay connected. The page must be idle with no unsent text. |
| Codex and Antigravity desktop | When you return and send a message, the client checks whether the previous conversation has been idle long enough. |
| Unreset MCP | Request a review and submit it from an authorized chat. There is no independent wake timer. |

The interval determines when a review becomes eligible. Sleep, stopped services and lost connections can delay it. Automatic reviews use your model and may consume quota or incur charges.

**How do I know it was saved?** Ask for the receipt for the last review. Switch from the default summary to a detailed receipt to inspect writes, verification and source coverage. A completed check may find no new facts. If interrupted, resume the same batch in the original client. To change connections on Mac, follow the included `Connect.md`. On Windows, rerun the graphical installer, select the existing directory, role and app, save and reload the client.

## Retrieval modes and disk space

- **Local retrieval · 15 GB free space recommended:** Run the default 4B embedding model and a reranker locally, on CPU or with compatible GPU acceleration. Retrieval stays on your device. The default 4B embedding weights are about 2.50 GB, reranker weights about 0.26 GB, and the Ollama download about 1.60 GB.
- **External APIs · 5 GB free space recommended:** Use compatible embedding and reranking endpoints without a dedicated GPU. Empty Windows baseline: about 2 GB on disk for the app, runtime and empty database, and about 0.5 GB idle backend RAM. The memory database can stay local; your provider receives the text it processes.
- **Local models are replaceable, too:** Choose compatible embedding and reranking models. Changing the embedding model may require rebuilding the index.

For ordinary fresh Windows installs. Allow more space for bulk imports or long-term backups.

## Bring your history with you

- **Install locally.** The memory backend runs natively on Windows x64 and Apple silicon Macs. The Windows installer includes Python. On an Apple silicon Mac running macOS 15 or later, unzip the package and open `Unreset.app` and choose the bilingual graphical wizard or **Copy for AI** from the welcome screen. Both use the same ZIP; `Install.command` is an alternate way to open the app. All seven included adapters work without Docker or coding. Follow each app’s sign-in and authorization steps.
- **Import conversations.** On Windows and Mac, split your ChatGPT, Claude, DeepSeek or Gemini export into batches. Review each batch, import it for the selected role and verify the receipt. You can resume after an interruption. On Mac, run bash run.command history --help in the installation directory to get started. For ordinary web chats, use the included Markdown template. Scheduled imports check the selected role’s inbox for prepared Markdown files. They do not sign in to chat services. On Mac, use bash run.command archive --help to prepare batches from existing local sessions in five supported clients. Review the batches before importing them. The included guide explains how to enable login startup, daily imports, health checks and rotating file snapshots. These tasks are off by default. File snapshots exclude the long-term memory database. Use a full backup for that.
- **Back up and move.** Encrypted backup, restore and migration tools are included. You retain local access to read, search, export, back up, restore and migrate your data even if your license ends. Cloud AI providers still process the content sent to them.
- **Connect another app.** Explore the [seven adapters](adapters/README.md) and [offline example](developer/README.md). Custom integrations require development. Automatic review depends on what the host exposes.

[Setup](https://unreset.app/en/#docs) · [Architecture](research/ARTICLE.md) · [Evaluation evidence](research/EVIDENCE.md) · [support@unreset.app](mailto:support@unreset.app)
