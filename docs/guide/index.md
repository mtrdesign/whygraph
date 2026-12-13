# User Guide

You've added a repo to the portal and connected an editor. This guide explains how the pieces fit
together - and how to get the most out of each.

The flow is simple. The portal **scans** a repo to build the evidence database and refresh the CodeGraph
index. Your editor connects to the project's **MCP endpoint** on the portal, which reads that database.
As you work, the endpoint's **tools, resources, and prompts** answer "why does this code exist?" from
history. Chat answers the same questions in the browser, and **notes** keep what the history
cannot say. The **agent harness** (a short block and a few skills the portal installs) tells the
agent when to ask.

Start with the concepts, then dig into whichever piece you need.

<div class="grid cards" markdown>

-   :material-lightbulb-on:{ .lg .middle } __Concepts__

    ---

    Evidence vs rationale, and how WhyGraph splits work with CodeGraph.

    [:octicons-arrow-right-24: Concepts](concepts.md)

-   :material-radar:{ .lg .middle } __Scanning your repo__

    ---

    The scan phases, the scan types, branch membership, and the keep-fresh git hooks.

    [:octicons-arrow-right-24: Scanning](scanning.md)

-   :material-application-edit:{ .lg .middle } __Wiring your editor__

    ---

    The agents the portal connects: Claude Code and Cursor.

    [:octicons-arrow-right-24: Editors](editors.md)

-   :material-connection:{ .lg .middle } __Using WhyGraph (MCP)__

    ---

    How an agent calls the tools, resources, and prompts mid-task.

    [:octicons-arrow-right-24: MCP usage](mcp-usage.md)

-   :material-graph-outline:{ .lg .middle } __The Explorer__

    ---

    The portal's web view of the graph, evidence, and rationale.

    [:octicons-arrow-right-24: Explorer](playground.md)

-   :material-chat-processing-outline:{ .lg .middle } __The Chat assistant__

    ---

    Ask questions in English; it calls WhyGraph's tools and charts the answers.

    [:octicons-arrow-right-24: Chat](chat.md)

-   :material-note-text-outline:{ .lg .middle } __Project notes and team instructions__

    ---

    Decisions, constraints and rules your team records. Agents read them before they change code, and a project admin's confirmed instructions go into the agent's rules file.

    [:octicons-arrow-right-24: Project notes](notes.md)

-   :material-clipboard-list-outline:{ .lg .middle } __Planning a change__

    ---

    The agent harness and `/wg-plan`: a checked plan, approved by you, before a larger change.

    [:octicons-arrow-right-24: Planning](planning.md)

-   :material-text-search:{ .lg .middle } __Searching the history__

    ---

    Find the commits that answer a topic, by keyword or by meaning.

    [:octicons-arrow-right-24: Search](search.md)

-   :material-file-document-multiple-outline:{ .lg .middle } __Sharing plans__

    ---

    Commit your plans, so the portal links them to the code and the pull requests.

    [:octicons-arrow-right-24: Plans](plans.md)

-   :material-head-cog-outline:{ .lg .middle } __How the harness is designed__

    ---

    Why the always-on block and the skills are shaped the way they are, with the numbers behind it.

    [:octicons-arrow-right-24: Harness design](harness-design.md)

</div>
