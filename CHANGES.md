# Novità: criticità ibrida, Solution Design, stile Spike Reply

Recap delle modifiche di questo rilascio. Dettagli tecnici nel README
(sezioni *Aggiornare dopo un `git pull`* e *Criticità delle interviste*).

## Come aggiornare

`git pull` e riavvio di chat e dashboard, con Docker (PostgreSQL) acceso.
All'avvio `schema.py` aggiunge da solo le colonne nuove e non cancella niente.
Non serve rieseguire `create_tables.py` né `seed.py`.

## Interviste di esempio (opzionale)

In `examples/interviews.json` ci sono 8 interviste di prova, con dati inventati, su 7 clienti. Tra queste c'è
un'intervista Target DB completa (30 domande) per "Portale Fornitori e Subappalti" di Cantieri Tirreno.
Hanno già la revisione delle risposte, quindi si possono provare subito criticità e Solution Design. Per importarle:

```powershell
.\venv\Scripts\python.exe .\example_interviews.py import --dry-run
```

```powershell
.\venv\Scripts\python.exe .\example_interviews.py import
```

Il primo comando mostra cosa verrebbe aggiunto, il secondo lo aggiunge. Lo script aggiunge solo le
interviste che non ci sono già (stesso cliente e sistema), non modifica né cancella niente e si può
rilanciare senza creare doppioni. Non importa le chat di Chainlit: le interviste si vedono in dashboard,
ma non le conversazioni originali.

## Dashboard admin

- **Overview**:
  - sistemi target raggruppati per tipo di connettore (AD/Azure, SAP, Database, LDAP, Generic);
  - una coda di priorità con i sistemi più critici in cima.
- **Questions**: paginazione e filtri.
- **Interviews**:
  - l'utente che ha svolto l'intervista è visibile solo nel dettaglio;
  - nel dettaglio la lista delle domande ora scorre correttamente.
- **Clients**: pagina ridisegnata per generare i Solution Design.
  - Per ogni cliente: sistemi, completezza, criticità e punti da chiarire.
  - Generazione per singolo sistema, oppure un documento unico se il cliente ha più sistemi.

## Criticità delle interviste (ibrida)

- **Revisione automatica.** A fine intervista la chat fa rivedere ogni risposta all'LLM, in un nuovo step "Revisione delle risposte".
  - Ogni risposta risulta *clear*, *partial*, *vague* o *missing*.
  - Lo stato è calcolato nel codice, non scelto dal modello.
  - Ogni punto aperto riporta la frase della risposta su cui si basa, così le allucinazioni sono limitate.
- **Criticità suggerita**: il punto aperto peggiore più un quarto di tutti gli altri, fino a 100.
  - Ogni punto vale la criticità della domanda × quanto la risposta resta aperta.
  - Così contano sia una sola risposta critica poco chiara sia molti punti minori.
- **Nel dettaglio dell'intervista**:
  - l'elenco "To clarify with the system owner", con la domanda da rifare;
  - il pulsante "Review answers" (anche per le interviste vecchie);
  - un campo per confermare o sostituire la criticità. Se resta vuoto vale il suggerimento.
- In tutta la dashboard si usa la criticità effettiva: quella confermata se c'è, altrimenti quella suggerita.

## Solution Design (Word)

- **Contenuto**:
  - un prompt dedicato per ogni tipo di sistema (corretto il caso LDAP, che finiva sul prompt generico);
  - regole di stile per ottenere testi tecnici e tabelle invece di prosa generica.
- **Formattazione**:
  - copertina, indice, intestazione e piè di pagina con numero di pagina;
  - tabelle curate, elenchi annidati;
  - i punti `[TO BE DEFINED]` evidenziati.
- **Documento per cliente**:
  - le sezioni comuni compaiono una sola volta;
  - un capitolo per ogni sistema;
  - i capitoli vengono generati in parallelo.
- **Completezza garantita**:
  - dopo la generazione si controlla che ogni nome tecnico, valore e numero dell'intervista sia nel documento;
  - quelli mancanti vengono aggiunti nella sezione giusta, senza riscrivere il resto;
  - in appendice c'è sempre l'intervista completa (domanda/risposta, testo originale);
  - nel messaggio di download compare quanti fatti dell'intervista sono inclusi (es. `145/145`).
- **Punti aperti**: a fine documento, la tabella dei punti da chiarire con il target system owner.

## Stile Spike Reply

- Dashboard e chat con la stessa palette: verde petrolio `#004A57` per gli sfondi, giallo `#F1B901` per le azioni principali.
- L'omino Spike, ricostruito in vettoriale, è usato come:
  - logo della sidebar e della pagina di login;
  - favicon;
  - avatar dell'assistente in chat.
- Il tema della chat è in `public/theme.json`.
- Se si vede ancora la vecchia icona, basta Ctrl+F5.

## File nuovi

| File | Contenuto |
|---|---|
| `answer_review.py` | revisione LLM delle risposte |
| `scoring.py` | completezza e criticità suggerita |
| `schema.py` | aggiornamento automatico dello schema del DB |
| `solution_design_docx.py` | generazione del documento Word |
| `design_coverage.py` | controllo e completamento dei fatti dell'intervista |
| `example_interviews.py`, `examples/interviews.json` | interviste di esempio e import opzionale |
| `static/spike-logo.svg`, `public/*` | logo e tema |
| `tests/test_*.py` | test nuovi: revisione, schema, Solution Design, coverage |

## Test

```powershell
$env:PYTHONPATH='.'; .\venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
```

73 test. Gli unici 2 errori (`test_document_flow`) c'erano già prima di queste modifiche.

## Problema noto

Nella chat, le risposte date durante l'identificazione degli "Others" (es. nomi di
tabelle e colonne) non vengono salvate tra le risposte. Nel Solution Design quei
punti risultano quindi `[TO BE DEFINED]`.
