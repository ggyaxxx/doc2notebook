# doc2notebook

Automazione "prodotto + versione → notebook Gemini Notebook (ex NotebookLM)" per la
documentazione Red Hat (docs.redhat.com).

Cosa fa, in un comando:
1. **Inventory** — elenca tutti i "libri" (sezioni) della doc per prodotto+versione
2. **PDF** — risolve i PDF interi di ogni libro (o li scarica localmente)
3. **Notebook** — crea uno o più notebook Gemini Notebook con le fonti (rispettando il
   limite di fonti dell'account, spezzando in più notebook se serve)
4. **Ask** — fa domande Grounded al notebook creato

## Setup

```bash
cd ~/doc2notebook
uv venv .venv && uv pip install -e .
.venv/bin/python -m playwright install chromium   # se non già fatto
.venv/bin/doc2notebook login                      # login Google UNICAMENTE UNA VOLTA
```

`login` apre una finestra Chromium: accedi col tuo account Google (quello di NotebookLM).

## Uso CLI

```bash
# 1. elenca i libri di OpenShift 4.17
.venv/bin/doc2notebook inventory openshift 4.17

# 2. crea un notebook con alcuni libri (i PDF vengono fetchati da NotebookLM:
#    non serve scaricarli noi)
.venv/bin/doc2notebook notebook openshift 4.17 \
    --books architecture,monitoring,getting_started,installation_overview

# 3. oppure TUTTI i libri (crea N notebook in base al limite del tuo account)
.venv/bin/doc2notebook notebook openshift 4.17 --all

# 4. domanda Grounded al notebook
.venv/bin/doc2notebook ask "https://notebooklm.google.com/notebook/XXXX" \
    "Quali sono i requisiti di rete per l'installazione su bare metal?"
```

Alias prodotto: `openshift`/`ocp` → `openshift_container_platform`, `rhel`, `ros`.
Per altri prodotti usa lo slug completo (vedi l'URL su docs.redhat.com).

### Opzioni utili

| opzione | significato |
|---|---|
| `--mode urls` (default) | NotebookLM scarica i PDF dai URL (lento per molti libri, zero storage) |
| `--mode files` | scarica i PDF localmente (Playwright) e li carica come file |
| `--proxy http://host:port` | egress proxy per docs.redhat.com (serve su IP datacenter) |
| `--per N` | max fonti per notebook (default = limite account) |
| `--name "..."` | nome notebook |

## Note tecniche / limiti

- **docs.redhat.com (Akamai) blocca gli IP datacenter**: da questa macchina l'inventario
  funziona via proxy reader (r.jina.ai), ma il download diretto dei PDF no → per `--mode files`
  serve un proxy egress o una macchina non bloccata. Per questo il default è `--mode urls`.
- **Limiti fonti per notebook** (account consumer): Free 50 · AI Plus 100 · AI Pro 300 ·
  Ultra 500/600. L'account in uso è **AI Pro (300 fonti)**: OpenShift 5.0 (118 libri)
  sta in **un solo notebook**. Con account Free `--all` spezza automaticamente in N.
- **Fonti troppo grosse**: un libro-PDF molto grande può superare il limite per-fonte e
  fallire: il tool lo segnala e continua; escludilo con `--books` o spezza con `--per`.
- NotebookLM = **Gemini Notebook** (rebrand Google, luglio 2026); l'API ufficiale è solo
  Enterprise. Questo tool usa [notebooklm-py](https://github.com/teng-lin/notebooklm-py)
  (API non ufficiale, MIT) — gli endpoint interni possono cambiare.
- **Ingestione URL**: in `--mode urls` le fonti PDF vengono accodate con una chiamata
  non bloccante (`AddSourcesAsync`) e processate in background da Google; lo stato si
  vede nella UI di NotebookLM o con `doc2notebook ask`.
- **MCP**: il server usa `mcp<2` (FastMCP v1); mcp 2.x ha rinominato le API.

## MCP server (OpenCode / Codex / Claude)

Esposizione come tool MCP — così l'agente fa tutto da solo:

```bash
.venv/bin/doc2notebook-mcp   # stdio
```

Config (OpenCode `mcp.json` / `opencode.json`):
```json
{
  "mcp": {
    "doc2notebook": {
      "command": "/home/dscrimie/doc2notebook/.venv/bin/doc2notebook-mcp",
      "enabled": true
    }
  }
}
```

Tool esposti:
- `doc_inventory(product, version)` — lista libri
- `doc_download(product, version, books, out_dir, proxy)` — PDF locali
- `doc_notebook(product, version, books, name, mode, per, proxy)` — crea i notebook
- `doc_ask(notebook_ref, question)` — domanda Grounded

Esempio conversazionale: *"creami un notebook con la doc OpenShift 4.18 su
installazione e networking, poi chiedimi come si fa l'upgrade in-place"*.

## Roadmap / idee

- [ ] modalità `md`: scrape delle pagine HTML (via jina) → un markdown per libro →
      sorgenti .md (fallback quando nemmeno gli URL PDF funzionano)
- [ ] preset per categoria (install, networking, security, storage, monitoring, api)
- [ ] sync ricorrente quando esce una nuova minor (cron + automation)