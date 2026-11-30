<div align="center">

![calibre-mcp icon](art/icon.svg)

# calibre-mcp

**Ask Claude about the books you own.**

Search your [calibre](https://calibre-ebook.com) library, search *inside*
the books, pull exact quotes, and read back your own highlights. It all stays
on your computer.

[![Latest release](https://img.shields.io/github/v/release/sivori/calibre-mcp?label=release&color=2f6f73)](https://github.com/sivori/calibre-mcp/releases/latest)
[![calibre 6+](https://img.shields.io/badge/calibre-6%2B-2f6f73)](https://calibre-ebook.com)
[![MCP](https://img.shields.io/badge/MCP-server-2f6f73)](https://modelcontextprotocol.io)
[![License: GPL v3](https://img.shields.io/badge/license-GPL--3.0-2f6f73)](LICENSE)

![Claude searching a calibre library for Gutenberg and quoting the passage it found](art/demo.png)

</div>

## Ask things like

> **"Find where the whale is first described in Moby-Dick and quote it."**
> Claude searches the text, pulls the passage from your copy, and cites it.
> No quoting from memory.

> **"Summarize everything I've highlighted about habit formation, with the book for each."**
> Your highlights and notes from calibre's viewer, gathered across books.

> **"What do I own by Ursula K. Le Guin, and which haven't I highlighted?"**
> Metadata search in calibre's own syntax, crossed with your annotations.

> **"Which of my books mention the printing press?"**
> Full-text search across every book, one snippet per match.

## Why it's different

- **Your actual books.** Answers come from the text in your library, not from
  what the model half-remembers. Quotes are word for word, with title and
  author.
- **Your reading, too.** Highlights and notes you made in calibre's viewer are
  available to Claude, so it knows what *you* found important.
- **Read-only by default.** No tool can change a book, a tag or a highlight
  until you allow changes in the plugin settings. Then each change needs your
  approval of a plan first. See [Change the library](#change-the-library).
- **Local.** The server listens on `127.0.0.1` only. Nothing is uploaded
  except what Claude reads to answer you. [Privacy policy](PRIVACY.md).
- **Zero dependencies.** Standard-library Python on both sides; nothing to
  `pip install`.

## Quick start

**1. Install the calibre plugin** (calibre 6 or later)

Download `calibre-mcp-<version>.zip` from the
[latest release](https://github.com/sivori/calibre-mcp/releases/latest). In
calibre, go to **Preferences → Plugins → Load plugin from file**, choose the
zip, and restart calibre.

**2. Connect Claude** (Claude Code, or Cowork on your computer)

Add **Calibre Library** from the Claude plugin directory, or in Claude Code:

```sh
claude plugin marketplace add sivori/calibre-mcp
claude plugin install calibre-mcp@sivori-calibre
```

**3. Turn on full-text search** (for searching inside books and quoting)

In calibre: **Preferences → Searching → Full text search**, then let it
index. Metadata search and highlights work without it.

That's it. Keep calibre open, and ask away.

<details>
<summary><b>More install options and requirements</b></summary>

- The Claude plugin runs `mcp/bridge.py` with your system `python3` (3.8 or
  later; on macOS it comes with the Xcode Command Line Tools or Homebrew). If
  calibre is closed, the tools say so instead of failing silently.
- It runs in Claude Code and in Cowork sessions on your computer, not in
  claude.ai chat on the web or phone, which doesn't run local servers.
- To build the calibre plugin yourself: `./build.sh` in a checkout, or install
  straight from it with `calibre-customize -b calibre_mcp`. On macOS,
  `calibre-customize` and `calibre-debug` are in
  `/Applications/calibre.app/Contents/MacOS/`.
- Add the **MCP** button to a toolbar under **Preferences → Toolbars & menus**
  to see the server's status, copy the connect command, or stop and start
  the server.
- Changed the port in calibre? Set `CALIBRE_MCP_PORT` in the environment
  Claude runs in.
- Without the Claude plugin, add the server to Claude Code directly:
  `claude mcp add --transport http calibre http://127.0.0.1:8395/mcp`

</details>

## Tools

| Tool | What it does |
| - | - |
| `library_info` | Book count, full-text indexing status, annotation count |
| `search_books` | Metadata search in calibre syntax: `author:dickens`, `tags:Fiction and pubdate:<1900`; `offset` gives the next page |
| `library_stats` | Counts by format, language and identifier, and the books with gaps: no cover, ISBN, description and more |
| `get_book` | Full metadata for one book, including description and custom columns |
| `list_categories` | Tags, authors, series, publishers or languages, with counts |
| `search_full_text` | Search inside the books; one highlighted snippet per matching book |
| `get_passage` | A longer passage around a match, for quoting in context |
| `get_annotations` | Highlights and notes from the calibre viewer, optionally filtered |
| `find_duplicates` | Groups of books with the same title and first author |
| `get_cover` | The cover image of a book, scaled down |

## Change the library

The tools below appear only when you turn on **Allow MCP clients to change the
library** in the plugin settings. They are off by default. After you change the
setting, reconnect the MCP client, so that it gets the new list of tools.

| Tool | What it does |
| - | - |
| `update_metadata` | Change the title, authors, tags, series, rating, description, publisher, date, languages or identifiers of a book |
| `update_metadata_bulk` | Set the same fields on many books, or add or remove tags, authors or languages |
| `rename_author`, `rename_tag`, `rename_series` | Rename in every book; merges with a name that exists |
| `merge_books` | Move the formats of duplicate books to one book, then remove the duplicates |
| `remove_books` | Move books to the calibre trash |
| `set_cover` | Set the cover from a local image file |
| `add_books` | Add e-book files or folders |
| `download_metadata` | Look up a book in the metadata sources of calibre and rank the candidates |
| `apply_downloaded_metadata` | Set the metadata (and a cover) of a candidate on the book |
| `convert_books` | Convert books to another format in the calibre job queue |
| `conversion_status` | Show the state of the conversions |

Each change takes two calls. The first call changes nothing and returns a plan
and a token. The client applies the plan only when it sends the token back, and
the skill tells Claude to ask you first. The token includes the current values,
so the client cannot apply a plan that is out of date.

The plugin keeps copies of the library database in
`plugins/calibre_mcp_backups/<library id>/` in the calibre settings folder. In
the plugin settings, under **Database backup strategy**, you select one or both
strategies:

- **Once per day**: a copy before the first change of each day
  (`daily-YYYYMMDD.db`).
- **Before each change**: a copy before each change (`write-…db`).

Each strategy keeps its own number of copies (7 by default) and deletes older
ones. A copy takes about 0.3 s for a database of 70 MB. The copies contain only
the database, not book files or covers. Removed and merged books go to the
calibre trash, so
you can restore them with **Remove books → Restore recently deleted**. calibre
shows each change at once, as it does for changes from its content server.

### Metadata downloads

`download_metadata` uses the metadata sources that you enabled in calibre
(**Preferences → Metadata download**), such as Google and Amazon. It sends the
title, the authors and the identifiers of the book to these sources.

Sources often find a different book or a different edition. So the tool compares each
candidate with the book: the title, the authors and the ISBN. It gives a
confidence (high, medium or low), and puts the best match first. A candidate
with an extra author, such as an adapter, gets a lower confidence. If no
candidate matches well, Claude can try again with a corrected title, authors
or ISBN.

`apply_downloaded_metadata` sets the candidate on the book, after a plan.
It does not use the fields that you ignore in the calibre download settings.
It adds the tags of the candidate to the tags of the book, and adds only the
identifiers that the book does not have. It keeps your form of an author name. With `cover`, it also downloads a cover.

### Conversion

`convert_books` puts the conversions in the calibre job queue, as the
**Convert books** button does, and opens no dialog. calibre uses the
conversion settings saved for each book, or else its default settings. The tool
skips a book that has the output format already, unless you allow Claude to
replace it. The database copies do not contain book files, so you cannot
restore a replaced format from them. `conversion_status` shows when the jobs
finish.

## Codex and other MCP clients

The calibre side is a plain MCP server, so any client that runs local
servers can use it. In the [Codex CLI](https://github.com/openai/codex):

```sh
codex mcp add calibre --url http://127.0.0.1:8395/mcp
```

That writes this to `~/.codex/config.toml`:

```toml
[mcp_servers.calibre]
url = "http://127.0.0.1:8395/mcp"
```

For a client that only runs stdio servers, use the bridge from a checkout
instead. It works the same way and starts even when calibre is closed:

```sh
codex mcp add calibre -- python3 /path/to/calibre-mcp/mcp/bridge.py
```

OpenAI's plugin directory only takes MCP servers at public HTTPS URLs, so
calibre-mcp isn't listed there. Your library never leaves your machine.

## Settings

**Preferences → Plugins → Calibre MCP → Customize plugin**: the port (default
`8395`) and whether the server starts with calibre. There you can also let MCP
clients change the library (off by default).

## Privacy and security

- Binds to `127.0.0.1` only; it is not reachable from other machines.
- Rejects requests whose `Host` or `Origin` header isn't localhost, so a web
  page can't reach it via DNS rebinding.
- Calibre's `template:` searches are disabled in `search_books`. They can run
  Python, which would let anyone who can send a query (including text that
  talks a model into searching for it) run code inside calibre.
- Book text, descriptions and annotations go to your MCP client as-is. Treat
  them like any other untrusted content an assistant reads.
- The Claude plugin's bridge talks only to `127.0.0.1`. It has no other
  network access and stores nothing. See [PRIVACY.md](PRIVACY.md).
- There is no authentication: any process on your machine can read the
  library while calibre runs. That is the same access those processes already
  have to the library folder.
- When you allow changes, the metadata download tools can send the title, the
  authors and the identifiers of a book to your calibre metadata sources. Other tools do not use the network.
- When you allow changes, any process on your machine can also change the
  library through the server. The plan and token protect against mistakes, not
  against a program that wants to do harm. Text in a book can also ask a model
  to make a change, so read each plan before you approve it.

## How it works

```
 Claude ──stdio──▶ mcp/bridge.py ──HTTP──▶ calibre-mcp plugin ──▶ calibre's database API
 (Code, Cowork)    (Claude plugin)   127.0.0.1:8395  (inside calibre)       (your open library)
```

The calibre plugin runs a small MCP server inside calibre itself. Because it
uses calibre's own database API, there are no lock conflicts with the running
app, and switching libraries in calibre switches what Claude sees. The Claude
plugin adds a stdio bridge, so Claude can start the server like any other
local tool, and a skill that teaches Claude calibre's two search syntaxes
and how to quote accurately.

### Protocol notes

The plugin uses only the Python standard library, because calibre bundles its
own Python and third-party packages such as the MCP SDK aren't available. It
implements the `initialize`-based protocol revisions (`2025-03-26` through
`2025-11-25`) with plain JSON responses: no SSE streams and no sessions.
Clients on newer per-request-metadata revisions get a `400` on their probe and
fall back to `initialize`, as the spec describes. Claude Code does this.

## Development

```sh
calibre-debug tests/run_tests.py
claude plugin validate .
```

The tests build a throwaway library in a temp directory (including a
full-text index), call the tools directly, over HTTP and through the
bridge (under the system `python3`, with calibre up and with nothing
listening), then delete it. If you change a tool's schema, refresh the
bridge's offline tool list with `calibre-debug tests/run_tests.py --
--export-tools`.

To try the Claude plugin from a checkout: `claude --plugin-dir .`

To try a change in the real app: reinstall with `calibre-customize -b
calibre_mcp`, then run `calibre-debug -g` so the plugin's output shows in your
terminal.

## License

[GPL v3](LICENSE), like calibre itself. Not affiliated with calibre or its
authors.
