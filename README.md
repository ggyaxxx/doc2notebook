# doc2notebook

Automazione **"prodotto + versione → notebook Gemini Notebook (ex NotebookLM)"** per
**qualsiasi prodotto Red Hat** su docs.redhat.com (OCP, RHEL, ODF, EAP, AMQ,
Satellite, JBoss, ... — 111 prodotti scoperti automaticamente).

Cosa fa, in pochi comandi:
1. **products / versions** — scopri prodotti e versioni disponibili
2. **inventory** — elenca tutti i "libri" della doc per prodotto+versione
3. **PDF / download** — risolve i PDF interi di ogni libro (o li scarica localmente)
4. **notebook** — crea uno o più notebook Gemini Notebook con le fonti (rispettando
   il limite di fonti dell'account, spezzando in più notebook se serve)
5. **ask** — fa domande Grounded al notebook creato

## Due generazioni di portale, entrambe supportate

docs.redhat.com ha due layout, il tool li rileva da solo per ogni prodotto+versione:

| | **legacy** (OCP, RHEL ≤ 9, ODF, EAP, JBoss, ...) | **portal** (RHEL 10, doc task-oriented) |
|---|---|---|
| libro | `/{product}/{version}/html/{slug}` | `/{product}/{version}/{sezione}-{slug}` |
| fonte NotebookLM (`--mode urls`) | **PDF intero** (`/pdf/{slug}/`, il server ignora il nome file) | **pagina HTML** SSR (i PDF di sezione sono su S3 privato, non fetchabili per URL) |
| `--mode files` | PDF scaricato localmente | markdown della pagina (via jina) |

## Setup

```bash
cd ~/Documents/Projects/doc2notebook
uv venv .venv && uv pip install -e .
.venv/bin/python -m playwright install chromium   # se non già fatto
.venv/bin/doc2notebook login                      # login Google UNICAMENTE UNA VOLTA
```

`login` apre una finestra Chromium: accedi col tuo account Google (quello di NotebookLM).

## Uso CLI

```bash
# 0. scopri prodotti e versioni
.venv/bin/doc2notebook products                    # slug + nome + versione latest
.venv/bin/doc2notebook versions rhel               # 10, 9, 8, 7, ...

# 1. elenca i libri (pdf = PDF intero, html = pagina SSR)
.venv/bin/doc2notebook inventory ocp 4.17
.venv/bin/doc2notebook inventory rhel 10
.venv/bin/doc2notebook inventory odf 5.0

# 2. crea un notebook con alcuni libri
.venv/bin/doc2notebook notebook ocp 4.17 \
    --books architecture,monitoring,getting_started,installation_overview

# 3. oppure TUTTI i libri (crea N notebook in base al limite del tuo account)
.venv/bin/doc2notebook notebook rhel 10 --all
.venv/bin/doc2notebook notebook odf 5.0 --all

# 4. scarica i libri localmente (PDF legacy / markdown portal)
.venv/bin/doc2notebook download odf 5.0 --all

# 5. domanda Grounded al notebook
.venv/bin/doc2notebook ask "https://notebooklm.google.com/notebook/XXXX" \
    "Quali sono i requisiti di rete per l'installazione su bare metal?"
```

Alias prodotto: `ocp`/`openshift`, `rhel`, `odf`/`ros`, `eap`, `amq`, `satellite`.
Per gli altri usa lo slug completo (lo vedi con `products` o nell'URL su docs.redhat.com).

### Opzioni utili

| opzione | significato |
|---|---|
| `--mode urls` (default) | NotebookLM fetcha i PDF (legacy) o le pagine HTML (portal) — zero storage |
| `--mode files` | scarica PDF/markdown localmente e li carica come file |
| `--proxy http://host:port` | egress proxy per docs.redhat.com (serve su IP datacenter) |
| `--per N` | max fonti per notebook (default = limite account) |
| `--name "..."` | nome notebook |
| `--books slug1,slug2` | solo alcuni libri (slugs da `inventory`) |

## Note tecniche / limiti

- **docs.redhat.com (Akamai) blocca gli IP datacenter**: da questa macchina le fetch
  passano via reader proxy (r.jina.ai, markdown e raw HTML). Con `--proxy` (o da
  macchine non bloccate) il Chromium diretto fa tutto da solo.
- **PDF legacy**: il server serve il PDF intero da `/pdf/{slug}/` qualunque sia il
  nome file nell'URL (verificato empiricamente); l'URL è costruito dallo slug e
  verificato prima dell'ingestione.
- **PDF portal (RHEL 10 & sim.)**: i PDF di sezione stanno su un bucket S3 privato
  (`AccessDenied` per fetch dirette), quindi la fonte è la pagina HTML del libro
  (SSR, piena di contenuto): testo senza figure, ma copre tutto.
- **Limiti fonti per notebook** (account consumer): Free 50 · AI Plus 100 · AI Pro 300 ·
  Ultra 500/600. L'account in uso è **AI Pro (300 fonti)**: OpenShift 5.0 (118 libri)
  sta in **un solo notebook**. Con account Free `--all` spezza automaticamente in N.
- **Fonti troppo grosse**: un libro-PDF molto grande può superare il limite per-fonte e
  fallire: il tool lo segnala e continua; escludilo con `--books` o spezza con `--per`.
- NotebookLM = **Gemini Notebook** (rebrand Google, luglio 2026); l'API ufficiale è solo
  Enterprise. Questo tool usa [notebooklm-py](https://github.com/teng-lin/notebooklm-py)
  (API non ufficiale, MIT) — gli endpoint interni possono cambiare.
- **Ingestione URL**: in `--mode urls` le fonti vengono accodate con una chiamata
  non bloccante (`AddSourcesAsync`) e processate in background da Google; lo stato si
  vede con `doc2notebook status <notebook>` o nella UI.
- **MCP**: il server usa `mcp<2` (FastMCP v1); mcp 2.x ha rinominato le API.

## MCP server (OpenCode / Codex / Claude)

Esposizione come tool MCP — così l'agente fa tutto da solo:

```bash
.venv/bin/doc2notebook-mcp   # stdio
```

Config (OpenCode `~/.config/opencode/opencode.json`):
```json
{
  "mcp": {
    "doc2notebook": {
      "command": "/home/dscrimie/Documents/Projects/doc2notebook/.venv/bin/doc2notebook-mcp",
      "enabled": true
    }
  }
}
```

Tool esposti:
- `doc_products()` — tutti i prodotti Red Hat (slug, nome, versione latest)
- `doc_versions(product)` — versioni disponibili
- `doc_inventory(product, version)` — lista libri (slugs + titoli + tipo pdf/html)
- `doc_download(product, version, books, out_dir, proxy)` — PDF/markdown locali
- `doc_notebook(product, version, books, name, mode, per, proxy)` — crea i notebook
- `doc_ask(notebook_ref, question)` — domanda Grounded

Esempio conversazionale: *"creami un notebook con tutta la doc di RHEL 10, poi
chiedimi come si fa l'upgrade in-place da 9"*.

## Roadmap / idee

- [ ] preset per categoria (install, networking, security, storage, monitoring, api)
- [ ] sync ricorrente quando esce una nuova minor (cron + automation)
- [ ] merge multi-prodotto in un solo notebook (es. OCP + ODF)