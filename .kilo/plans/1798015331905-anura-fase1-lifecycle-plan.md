# Piano tecnico Fase 1 — ANURA-TS-001 (revisione B1–B4)

**Stato:** progettazione in sola lettura. Nessuna modifica al repository, nessun branch, nessun checkout, nessun commit/push, nessuna implementazione. PR #648 invariata.  
**Base approvata:** `origin/feature` @ `cb079b0b55e252a7ac054fe1b6f57030ddc7b1f9`.  
**Perimetro:** Fase 1, `AtomicTaskManager` e `PoolGeneration`. Nessuna nuova dipendenza.

## 0. Dichiarazione dello stato operativo

- Repository: D3M-Sudo/Anura.
- Checkout attuale: branch `kilo/peach-violin-vtg`, HEAD `56593a72f44a52e9326d2ef2f522e32ee0928d7e` (`origin/development`).
- Base scelta per il futuro branch: `origin/feature` @ `cb079b0b` (non ancora creato).
- Nessun file creato o modificato nel repository.
- Nessun test eseguito; nessun risultato dinamico dichiarato superato.
- PR #648: OPEN, draft, invariata, base `feature` @ `cb079b0b`, head `fix/ui-modernization-aligned` @ `6699f8e6`.
- Il piano si ferma al Gate finale in attesa della valutazione del maintainer.

## 1. Obiettivo e obiettivi distinti

Rendere il lifecycle di `AtomicTaskManager` verificabile, separando cinque aspetti:

1. **Accettazione** della submission.
2. **Esecuzione** del lavoro da parte dell'executor/thread/processo.
3. **Cancellazione** (richiesta cooperativa, non prova di stop).
4. **Consegna** del risultato/callback (o soppressione).
5. **Rilascio delle risorse** (executor, Manager, proxy, cancellation map, generazione).

Un task può essere eseguito anche se il suo risultato è soppresso; una generazione non è libera finché esecuzione o risorse possedute sono attive.

## 2. Decisioni già approvate (non modificare)

| Elemento | Decisione |
|---|---|
| Repository | D3M-Sudo/Anura |
| Base Git | `origin/feature` @ `cb079b0b55e252a7ac054fe1b6f57030ddc7b1f9` |
| PR #648 | Separata e invariata |
| Perimetro | Fase 1, AtomicTaskManager e PoolGeneration |
| Dipendenze | Nessuna nuova dipendenza |
| Implementazione | Non ancora autorizzata |
| Creazione branch | Non ancora autorizzata |
| Checkout/spostamento HEAD | Non autorizzato |
| Commit/push | Non autorizzati |

## 3. Nuova macchina a stati completa

### 3.1 Due dimensioni indipendenti (risolve B2)

**Execution state** (ciclo di esecuzione del lavoro)

| Stato | Significato |
|---|---|
| `RESERVED` | Proprietà del task acquisita, admission contabilizzata, nessun submit ancora effettuato. |
| `SUBMITTING` | `submit()` in corso o appena restituito un Future, ma Future non ancora registrato nel `TaskRecord`. |
| `QUEUED` | Future valido registrato; lavoro accettato dall'executor; esecuzione iniziata o in attesa. |
| `RUNNING` | Esecuzione confermata (tramite hook del fake o del reale, quando disponibile). |
| `EXECUTION_FINISHED` | Il Future è terminato con successo (esito positivo, senza bloccare per verificarne i contenuti). |
| `EXECUTION_FAILED` | Il Future è terminato con eccezione. |
| `EXECUTION_UNKNOWN` | Il Future è completato ma l'esito non è stato determinato senza bloccare; non significa "esecuzione ancora in corso". |

**Delivery/result state** (ciclo della consegna del risultato)

| Stato | Significato |
|---|---|
| `CURRENT` | Il risultato è consegnabile se l'esecuzione termina con successo. |
| `SUPERSEDED` | Sostituito da un task più recente nella stessa lane; l'esecuzione può continuare, la consegna è soppressa. |
| `CANCEL_REQUESTED` | Cancellazione richiesta; non è prova di stop del worker. |
| `DELIVERY_SUPPRESSED` | Callback/result delivery soppressa (shutdown, superseded, ecc.). |
| `DELIVERED` | Notifica utente consegnata esattamente una volta. |
| `DELIVERY_FAILED` | Consegna fallita o eccezione nel callback; loggata, manager sano. |

**Regola di combinazione:** `TaskRecord` contiene entrambi i campi. Esempio valido: `execution=RUNNING`, `delivery=SUPERSEDED`. La generazione resta posseduta finché esiste almeno un task con `execution` non terminale (`RESERVED`…`RUNNING` oppure `EXECUTION_UNKNOWN` se il Future è ancora riferito) o risorse non rilasciate.

### 3.2 Stati generazione

| Stato | Significato |
|---|---|
| `INITIALIZING` | Creazione Manager/map/executor in corso. |
| `ACTIVE` | Accetta submission della generazione se manager è `RUNNING`. |
| `DRAINING` | Shutdown richiesto; nessuna nuova submission; cancellazione cooperativa; risorse IPC ancora vive. |
| `TERMINATING` | Join/terminazione in corso con attesa bounded. |
| `TERMINATED` | Worker/risorse terminate o verificate; rilascio completato. |
| `BROKEN` | `BrokenProcessPool` rilevato; condizione, non stato finale. |
| `FAILED` | Inizializzazione fallita con rollback; nessuna generazione pubblicata salvo `RETAINED`. |
| `RETAINED` | Terminazione o rilascio non verificabili; risorse ancora possedute, non riusate, riportate. |

### 3.3 Stati manager

`RUNNING -> SHUTTING_DOWN -> SHUTDOWN`, monotona. `SHUTDOWN` significa che `shutdown()` ha completato il proprio protocollo, non che tutte le risorse sono dispose.

### 3.4 Record e ricevute

**`TaskRecord`:** `task_id`, `generation_id`, `lane`, `execution_state`, `delivery_state`, `future` (nullable), `callback`, `errorback`, `on_superseded`, `timestamps`, `cancellation_receipt`, `callback_reservation`, `finalized` flag.

**`CancellationReceipt`:** `task_id`, `generation_id`, `lane`, `local_requested`, `local_signal_sent`, `ipc_delivery` (`delivered`/`unavailable`/`not_applicable`), `ipc_error`, `worker_termination_claimed` (sempre `False` finché non esiste API che lo dimostri), `delivery_suppressed`, `final_execution_state`, `final_delivery_state`, `receipt_timestamp`.

**`CallbackReservation`:** stati `NOT_RESERVED`, `RESERVED`, `QUEUED`, `STARTED`, `COMPLETED`, `FAILED`, `SUPPRESSED`; una sola transizione terminale tramite CAS; nessun contatore infinito.

**`ShutdownReport`:** `manager_state`, `outcome` (`CLEAN`/`DEGRADED`/`BLOCKED`), `pending_tasks`, `active_futures`, `retained_generations` (id + motivo), `ipc_released` (booleano da prova, non da ritorno di `shutdown()`), `termination_proven`, `started_callbacks`, `suppressed_callbacks`, `failed_callbacks`, `rejected_submissions`, `daemon_pending`, `timeout_used`, `resources_released`, `warnings`.

## 4. Protocollo di submission aggiornato (risolve B1)

1. **Reserva** sotto `_state_lock`: crea `TaskRecord` in `RESERVED`, conta l'admission, assegna lane e generazione corrente o richiede inizializzazione. La proprietà è acquisita qui. Rilascia il lock.
2. **Inizializzazione** se necessaria: acquisisce `_init_lock`, riverifica stato/admission, crea risorse, pubblica la generazione solo sotto `_state_lock` e solo se manager è `RUNNING` e admission attiva. Rollback in ordine inverso su fallimento/abbandono; nessuna pubblicazione tardiva dopo `SHUTTING_DOWN`.
3. **Pre-submit** sotto `_state_lock`: riverifica manager `RUNNING`, generazione corrente e task ancora current. Se non valido, finalizza `REJECTED`/`CANCEL_REQUESTED` senza submit. Se valido, passa a `SUBMITTING`. Rilascia il lock.
4. **Submit** fuori lock: chiama `executor.submit(...)`.
   - Se solleva: sotto lock finalizza `EXECUTION_FAILED` + `DELIVERY_FAILED`, programma `errorback` una volta. Non c'è Future, quindi nessun callback futuro. Non è `REJECTED` se l'executor potrebbe ancora eseguire (non applicabile: submit ha sollevato prima dell'accettazione).
   - Se restituisce un Future: il lavoro è stato accettato. Sotto lock, se ancora valido, registra il Future e passa a `QUEUED`. Se lo shutdown è iniziato nel frattempo, il task resta **accettato e tracciato** (non `REJECTED`), viene contato nel report e completato quando il Future termina.
5. **Done callback** fuori lock: `future.add_done_callback(...)`. Il callback acquisisce il lock, vede `QUEUED`/`RUNNING` con Future presente, aggiorna `EXECUTION_FINISHED`/`EXECUTION_FAILED`/`EXECUTION_UNKNOWN`, gestisce consegna/soppressione tramite `CallbackReservation`, rilascia il lock e dispatcha fuori lock. Una sola transizione terminale; nessuna doppia notifica.
6. **Task superseded ancora in esecuzione:** se una nuova submission sostituisce la lane mentre il vecchio task ha Future registrato, il vecchio passa a `delivery=SUPERSEDED` ma l'execution resta tracciata fino a `EXECUTION_FINISHED`/`EXECUTION_FAILED`/`EXECUTION_UNKNOWN`. Le risorse restano possedute; il callback utente è soppresso; la generazione non è libera.

**Shutdown durante submit:** se `submit()` è ancora in corso quando inizia lo shutdown, il task resta tracciato se il Future viene restituito; il report include il task pendente. Lo shutdown non finalizza come `REJECTED` un task accettato dall'executor.

## 5. Shutdown, Manager e terminazione (risolve B1, B3, B4)

### 5.1 Sequenza

1. Sotto lock: `RUNNING -> SHUTTING_DOWN`; snapshot generazioni/lane; nuove submission rifiutate; admission stabilizzata.
2. Acquisisce `_init_lock` in bounded; se è occupata da un'inizializzazione, attende fino alla deadline o riporta `BLOCKED` senza distruggere risorse incomplete.
3. Cancella tutte le lane fuori dal lock (richiesta cooperativa, non terminazione).
4. Thread pool: `shutdown(wait=False, cancel_futures=True)`, poi attesa bounded dei Future. I task ancora attivi restano pendenti nel report.
5. Process pool: `shutdown(wait=False, cancel_futures=True)`. Manager, proxy, map ed executor restano vivi finché i worker proprietari possono usarli.
6. `TERMINATING`: thread reaper/daemon owned dal manager chiama `executor.shutdown(wait=True)` con attesa bounded. Se completa, verifica join dei worker e poi `manager.shutdown()` con verifica del rilascio di proxy/map. Solo allora `TERMINATED`.
7. Se l'attesa bounded scade o `manager.shutdown()` non verifica il rilascio: `RETAINED`. Risorse conservate, nessun kill forzato, report con `termination_proven=False`, `ipc_released=False`, motivo e id generazione.
8. Callback: `RESERVED`/`QUEUED` -> `SUPPRESSED`; `STARTED` resta in esecuzione e conta come started; nessuna attesa del MainContext.
9. Outcome: `CLEAN` solo se tutte le generazioni sono `TERMINATED`, nessun task con execution non terminale, nessun Future attivo, nessuna prenotazione callback aperta, IPC rilasciato/verificato, thread worker joined/verificati. Altrimenti `DEGRADED` (residui documentati non critici) o `BLOCKED` (worker/risorse attive o non responsivi che impediscono una dichiarazione sicura).

### 5.2 `BaseManager.shutdown()` e escalation (risolve B3)

La documentazione Python 3.12 specifica che `BaseManager.shutdown()` può ricorrere a `terminate()` e `kill()` quando il processo Manager non termina entro `shutdown_timeout`. Il piano non dichiara assenza assoluta di ogni escalation possibile del runtime, ma dichiara **assenza di kill forzato esplicito da parte del codice Anura**.

Alternative da sottoporre al maintainer (nessuna scelta autonoma):

**Alternativa A — Accettare l'escalation automatica esclusivamente per il processo Manager:**
- Sicurezza: accettabile solo dopo aver verificato che nessun worker possa più utilizzare le risorse IPC (tutti i Future task della generazione sono terminali o in `DRAINING` senza riferimenti attivi alla map).
- Ownership: il Manager resta owned da `AtomicTaskManager`; l'escalation è un effetto collaterale della chiamata di `manager.shutdown()`, non una kill diretta di worker.
- Risorse residue: possibile rilascio forzato del processo Manager; se worker usano ancora la map, possono avere errori IPC (accettati come residui documentati).
- Impatto sul shutdown: più probabile raggiungere `TERMINATED`, ma con rischio di interruzione IPC.
- Evidenze verificabili: log di `manager.shutdown()`, stato del processo Manager se accessibile, conteggio di task terminali prima della chiamata.
- Compatibilità con assenza di kill forzato: parziale; il codice Anura non chiama `terminate()`/`kill()` direttamente, ma accetta che `manager.shutdown()` lo faccia internamente.

**Alternativa B — Evitare l'escalation e mantenere `RETAINED`:**
- Sicurezza: massima; nessun rischio di interruzione IPC mentre i worker possono usare la map.
- Ownership: risorse residue restano possedute da `AtomicTaskManager`/`GenerationReaper`.
- Risorse residue: executor, Manager, proxy, map e task possono restare vivi dopo `shutdown()`; il processo applicativo può uscire con risorse non dispose (reclaim OS).
- Impatto sul shutdown: `shutdown()` ritorna bounded ma outcome almeno `DEGRADED`, spesso `BLOCKED`; il processo applicativo non è garantito pulito.
- Evidenze verificabili: `termination_proven=False`, `ipc_released=False`, `RETAINED` nel report, risorse elencate.
- Compatibilità con assenza di kill forzato: totale.

### 5.3 Prova del rilascio effettivo del Manager (risolve B4)

- `manager.shutdown()` che ritorna **non è prova** di terminazione del processo Manager né di rilascio IPC.
- Non esiste API pubblica di `multiprocessing.Manager` che fornisca direttamente `is_alive()`/`join()` del processo Manager né garanzia di rilascio verificabile.
- La prova richiederebbe dettagli interni di `multiprocessing` (processo interno del Manager, pipe/connessione), non esposti in modo stabile.
- Distinzione nei report:
  - **Shutdown regolare:** `manager.shutdown()` ritornato senza eccezione + (se disponibile) verifica interna del processo Manager; `termination_proven=True`, `ipc_released=True` solo con prova esplicita.
  - **Escalation:** `manager.shutdown()` ritornato dopo `shutdown_timeout`; possibile `terminate()`/`kill()` interno; `termination_proven` solo se verificabile, altrimenti `False`; outcome almeno `DEGRADED`.
  - **Risultato non verificabile:** `termination_proven=False`, `ipc_released=False`, stato `RETAINED` o `BLOCKED`, motivo documentato.
- Quando non esiste prova sufficiente: non dichiarare `CLEAN`; assegnare `RETAINED` (se risorse possedute ma non critiche) o `BLOCKED` (se impediscono una dichiarazione sicura).

## 6. Retention e diagnostica (mantenuto da revisione precedente)

- Task attivi: record nelle generazioni, stati non terminali.
- Terminali recenti: tombstone in `TerminalTaskStore` bounded, con id, generazione, lane, stati terminali, ricevuta, timestamp, motivo, riassunto cancellazione. Nessun risultato, callback, traceback o frame.
- Scadenza: `task_state()` restituisce `UNKNOWN`; lookup distingue `RETENTION_EXPIRED` da `NEVER_EXISTED`/`UNKNOWN`.
- Limiti provvisori: 1024 tombstone, TTL 10 minuti, clock iniettabile, eliminazione FIFO/oldest. Soglie e contenuto da confermare dal maintainer.
- Le ricevute sono conservate nel tombstone; dopo scadenza non più recuperabili; nessuna inferenza di cancellazione dall'assenza del record.

## 7. Default shutdown e impatto chiamanti

- Raccomandazione transitoria Fase 1: `shutdown(timeout=0.0)` (chiude accettazione, cancella lane, avvia `DRAINING`/terminazione bounded, restituisce `ShutdownReport` senza attendere task/risorse) + `shutdown_and_drain(timeout)` esplicita per i test e per Fase 5.
- `main.do_shutdown()` resta invariato in Fase 1; ignora ancora il report, ma ora riceve log strutturato e `last_shutdown_report` accessibile. Limite tracciato, gestione esplicita rinviata a Fase 5.
- Non usare un default di 2 secondi: nessuna base specifica, cambierebbe timing senza necessità e ignora il report.
- Decisione richiesta al maintainer: confermare 0.0 transitorio o altro valore; confermare che `main.do_shutdown` non sia modificato in Fase 1.

## 8. Compatibilità chiamanti e scope

- Caller attuali di `execute_daemon`: `history_controller`, `tts_controller`, `clipboard_service`. Fase 1 definisce policy e report, non modifica i call site. Audit dei call site e segnalazione violazioni (daemon che modifica risorse condivise senza ownership) come task di validazione.
- API pubbliche preservate: `execute`, `execute_isolated`, `execute_daemon`, `cancel_lane`, `cancel_all_lanes`, `is_cancelled`, `_current_task_id`, `_cancellable`, `_current_lane_task_id`, `_lane_owns`, `shutdown`.
- Aggiunte: `cancel_task(task_id)`, `task_state(task_id)`, `shutdown(timeout=0.0)`, `shutdown_and_drain(timeout)`, `shutdown_report`/`last_shutdown_report`.
- Nessuna modifica a `silent_runner.py`, `screenshot_service.py`, `main.py`, `window.py`, `tts_controller.py`, `download_manager.py` in Fase 1.

## 9. Matrice aggiornata dei test

T01–T34 mantenuti e aggiornati dove necessario. T02, T20, T23 aggiornati per B1. Nuovi test T35–T44 per B1–B4. Sincronizzazione con `Event`, `Barrier`, fake deterministici, clock iniettabile; `sleep` solo come limite di guasto, non come sincronizzazione principale.

| ID | Requisito | Setup | Sincronizzazione | Azione | Risultato atteso | Cleanup |
|---|---|---|---|---|---|---|
| T01 | Nessuna resurrezione dopo SHUTDOWN | Manager freddo, task thread/process/daemon | Event/Barrier | shutdown, poi submit ex post, ripeti shutdown | Rifiuti espliciti, nessuna nuova fabbrica/executor, report terminale ripetibile | shutdown/reap, contatori fabbriche |
| T02 | Submission concorrente con shutdown contabilizzata | N producer con Barrier, task bloccanti | Barrier/Event | shutdown concorrente | Ogni submission accettato/rifiutato; nessun submit post-`SHUTTING_DOWN` se Future non accettato; task accettati tracciati fino a conclusione; report coerente | release, drain/reap, verifica task/risorse |
| T03 | Errore sincrono di submit | Executor falso con submit che solleva | — | execute/execute_isolated | `EXECUTION_FAILED` + `DELIVERY_FAILED`, errorback una volta, lane riutilizzabile | shutdown, verifica task terminale |
| T04 | Errore di Thread.start | Daemon con start patchato a fallire | — | execute_daemon | `EXECUTION_FAILED` + `DELIVERY_FAILED`, errorback una volta, nessun thread orfano | shutdown, verifica |
| T05 | Rollback inizializzazione parziale | Fabbriche che falliscono in ordine | Eventi di fallimento | submit isolated | Rollback inverso, nessuna generazione pubblicata, error esplicito, retry possibile | ispeziona fake, retry, shutdown |
| T06 | Retry dopo init fallito | Fallimento poi successo | Barrier/Event | due submit | Nessuna gen parziale; nuova id solo se pubblicata | shutdown/reap |
| T07 | Recupero effettivo BROKEN (R9) | Processo figlio `os._exit` o executor rotto; task vecchi, lane thread attiva | Event/Barrier, processo reale | submit, fallimento, nuovo submit, callback stale | Rilevamento vecchia gen, task vecchi `LOST`/`BROKEN_LOST`, nuova gen nuovo ID, nuova submission completa, lane thread intatte, stale ignorati, vecchia conservata | shutdown/reap entrambe, verifica no reuse |
| T08 | Callback BROKEN stale ignorato | Executor vecchio dopo sostituzione | Barrier | `_handle_broken_pool(old)` | Nuova gen non chiusa, nuova gen attiva | shutdown/reap |
| T09 | Cancel fuori lock | Token falso asserta lock non held; lane supersede | Event | cancel/new submit | Cancel fuori lock, vecchio `SUPERSEDED`, risultato scartato, `on_superseded` una volta | release, shutdown |
| T10 | Monotonia IPC / IPC unavailable | Map falso registra scritture; cancel concorrenti; map che fallisce | Barrier/Event | cancel multiplo, submit/cancel senza IPC | Nessun ritorno a non cancellato; richiesta locale prima di IPC; receipt `unavailable` distinta; `worker_termination_claimed=False` | chiudi fake, shutdown/reap |
| T11 | Cancel specifico e callback obsoleto | Task old/new, dispatcher | Event/Barrier | cancel old, nuovo submit, callback tardivi | Vecchio scartato, nuovo consegnato, cancel idempotente, nessuna modifica nuova | shutdown/reap |
| T12 | Isolamento lane | OCR/TTS/cleanup/clipboard/export concorrenti | Barrier/Event | submit/cancel cross-lane | Nessuna cancellazione cross-lane, latest-wins per lane | release, shutdown |
| T13 | Callback tardivo dopo shutdown | Task completato dopo SHUTDOWN | Event/Barrier | completamento/dispatch | Nessun callback utente, suppression/terminale, nessuna modifica nuova | reap, verifica contatori |
| T14 | Shutdown bounded con thread bloccante | Thread task su Event, drain breve | Event | shutdown_and_drain | Ritorno bounded, outcome `BLOCKED`/`DEGRADED`, task pendente, nessun join infinito | release, reap, verifica risorse |
| T15 | Process non bloccante/non-verificato | Process task attivo, executor falso/real | Event/Barrier | shutdown | Nessun `CLEAN` falso, termination/ipc non verificati, risorse `RETAINED` | reap/terminate esplicito, verifica |
| T16 | IPC non disponibile su submit/cancel | Map/proxy che fallisce | Event | submit isolated/cancel | Errore/receipt espliciti, nessun hang, nessuna falsa conferma | chiudi fake, shutdown |
| T17 | Registry/cleanup base | Task terminali, generazioni | — | completamenti/shutdown | Attivi rimossi, tombstone bounded, nessuna pulizia cross-generazione | reset store, reap |
| T18 | Daemon detached | Daemon bloccante, shutdown | Event | shutdown_and_drain | Ritorno, `DETACHED_RUNNING`, nessun join/kill, nessun `CLEAN` con risorsa | release daemon, verifica processo/risorse |
| T19 | Shutdown concorrente | Due thread shutdown | Barrier | shutdown simultanei | Una operazione/report, nessuna doppia distruzione, nessun deadlock | reap, verifica |
| T20 | Submission durante init + shutdown | Submitter holds init, shutdown concorrente | Barrier/Event | submit/shutdown | O completato poi annullato/rifiutato, oppure rifiutato; nessuna gen parziale pubblicata dopo `SHUTTING_DOWN`; nessun uso executor post-shutdown | rollback/reap, verifica |
| T21 | Test esistenti lane/default/unknown/broken/static shutdown | Test feature attuali | — | esecuzione | Verdi o aggiornati solo per privati/stringhe con coverage equivalente | fixture shutdown |
| T22 | Static/qualità | Repo | — | Ruff/compileall/typing/py3.12 | Clean o blocker documentati; nessuna nuova dipendenza | — |
| T23 | Future completo prima della registrazione definitiva | Executor falso restituisce Future già done | — | submit isolated | Una sola transizione terminale, una notifica/`on_superseded`, nessun task orfano/bloccato | dispatcher/reservations, shutdown |
| T24 | Race prenotazione callback vs shutdown | Dispatcher bloccato prima del wrapper; task completato; shutdown concorrente | Barrier/Event | dispatch + shutdown | Esito esattamente uno: `SUPPRESSED` o, se già `STARTED`, `COMPLETED`/`FAILED`; nessun contatore infinito | release gate, reap, verifica contatori |
| T25 | Callback codificata non eseguita in shutdown | Dispatcher tiene queued; task completato; shutdown | Event/Barrier | shutdown | Callback `SUPPRESSED` una volta, utente non invocato, generazione conservata, report pending/suppressed | release dispatcher no-op, reap |
| T26 | Callback soppresso/fallito una volta | Due prenotazioni: una queued, una utente che solleva | Event | dispatch/shutdown | Ognuna terminale una volta, decrementi corretti, `FAILED` loggato, manager sano | reset, shutdown |
| T27 | Retention terminale | N task oltre maxlen/TTL con clock falso | Clock falso | completamenti/inserimenti | Attivi rimossi, tombstone bounded, campi/receipt preservati, nessun risultato/callback/traceback | reset store, reap |
| T28 | Scadenza retention | Tombstone dentro TTL, poi clock oltre TTL | Clock falso | lookup/state | `task_state()` `UNKNOWN`, lookup `RETENTION_EXPIRED`, receipt non disponibile | reset |
| T29 | Manager ritorna dopo deadline | Manager creation bloccato su Event; submit con init deadline | Event/Barrier | submit/timeout/release | Caller ottiene timeout/REJECTED, attempt ABANDONED, nessuna pubblicazione; completion fa rollback; nessuna gen parziale | release creator, reap, ispeziona |
| T30 | Retenzione risorse BROKEN | Generazione rotta con executor/manager che non rilascia; task/callback pendenti | Event/Barrier | broken + shutdown_and_drain | Vecchia gen distinta, task `LOST`, risorse `RETAINED`, no reuse, nuovo gen separato, esito non `CLEAN` | reap esplicito, verifica vecchia/non nuova |
| T31 | Cleanup successivo generazione pendente | Come T30, fake che completa rilascio | Event/Barrier | reap_generations | `TERMINATED`, risorse dispose/verificate, report aggiornato, nuova gen intatta | verifica, reset |
| T32 | Daemon continua durante shutdown | Daemon bloccante su Event, shutdown | Event/Barrier | shutdown/release | Ritorno, `DETACHED_RUNNING`, nessun join/kill, nessun `CLEAN`, nessuna terminazione falsa | release, verifica processo/risorse |
| T33 | Impossibile `CLEAN` con risorse possedute | Task process/thread/daemon pendente o gen `RETAINED` | Event/Barrier | shutdown_and_drain breve | Esito non `CLEAN`, pending/termination_unverified/ipc_not_released nel report | terminate/reap esplicito, verifica |
| T34 | Recupero BROKEN con callback obsoleti e cleanup | Gen rotta con callback pendenti, nuova gen, task thread attivi | Barrier/Event | broken, nuovo submit, callback stale, reap | Rilevamento, isolamento, nuova submission completa, lane thread intatte, stale ignorati, vecchia `TERMINATED`/`RETAINED` correttamente, nuova non toccata | reap entrambe, verifica no reuse |
| T35 | Future accettato prima dello shutdown, registrato dopo | Executor falso restituisce Future in `submit`; thread chiamante rallentato tra submit e registrazione; shutdown avviato prima della registrazione definitiva | Barrier/Event | submit + shutdown concorrenti | Task accettato e tracciato; non `REJECTED`; Future registrato; completamento effettivo conteggiato nel report; release solo dopo verifica | shutdown/reap, verifica stato finale |
| T36 | Task superseded ancora in esecuzione | Vecchio task con Future registrato; nuova submission stessa lane; vecchio worker continua | Event/Barrier | nuovo submit | Vecchio: `execution` resta tracciato fino a `EXECUTION_FINISHED`/`FAILED`/`UNKNOWN`; `delivery=SUPERSEDED`; callback utente soppressa; risorse possedute; generazione non libera | release vecchio, shutdown/reap |
| T37 | Callback soppressa mentre worker continua | Task con Future non ancora terminato; shutdown avviato; delivery soppressa | Event | shutdown + completamento Future | Callback `DELIVERY_SUPPRESSED`; task execution raggiunge stato terminale; risorse rilasciate solo dopo esecuzione e delivery terminate | shutdown/reap |
| T38 | Retention task logicamente superseded ma non terminato | Task vecchio `SUPERSEDED` con Future attivo | Event | shutdown | Task rimane nel report come pendente/attivo finché execution non termina; non rimosso prematuramente | release vecchio, shutdown/reap |
| T39 | Impossibile `CLEAN` con Future ancora attivo | Task con Future attivo; shutdown breve | Event | shutdown_and_drain | Esito non `CLEAN`; `active_futures > 0` nel report; `resources_released=False` | terminate/reap esplicito, verifica |
| T40 | Manager shutdown con terminazione regolare | Manager fake/real che termina entro deadline | Event | shutdown | `termination_proven=True`, `ipc_released=True` (se prova disponibile), generazione `TERMINATED`, outcome `CLEAN` se nessun altro residuo | reap, verifica |
| T41 | Manager shutdown con escalation | Manager che non termina entro `shutdown_timeout` (documentato Python 3.12) | Event | shutdown | `manager.shutdown()` ritorna; possibile escalation interna; `termination_proven` solo se verificabile, altrimenti `False`; outcome almeno `DEGRADED`; nessun kill diretto di worker da codice Anura | reap, verifica residui |
| T42 | Manager shutdown non verificabile | Manager senza API di verifica del processo; nessuna prova di rilascio | Event | shutdown | `termination_proven=False`, `ipc_released=False`, stato `RETAINED`/`BLOCKED`, motivo documentato | verifica residui, nessun `CLEAN` |
| T43 | Risorse IPC conservate quando terminazione non verificata | Executor/Manager/map vivi; worker potenzialmente usano map | Event | shutdown_and_drain breve | `ipc_released=False`; Manager/map/executor non distrutti; `RETAINED`; nessun rilascio anticipato | reap esplicito, verifica |

Nota: T40–T42 possono essere parzialmente non verificabili se l'ambiente non espone il processo Manager; in tal caso vanno dichiarati "non verificati" con evidenze mancanti.

## 10. Matrice di tracciabilità B1–B4

| Rilievo | Sezione piano | Componenti coinvolti | Test | Stato |
|---|---|---|---|---|
| B1 — Race submit/shutdown | §4, §5 | `TaskRecord`, `ExecutionGeneration`, `ProcessPoolGeneration`, `ShutdownReport` | T02, T20, T23, T35, T36, T38, T39 | Progetto definito; verifica pendente |
| B2 — Separazione execution/delivery | §3.1–§3.4, §4 | `TaskRecord`, `CancellationReceipt`, `CallbackRegistry`, `GenerationReaper`, `TerminalTaskStore`, `ShutdownReport` | T36, T37, T38, T13, T17 | Progetto definito; verifica pendente |
| B3 — `BaseManager.shutdown()` escalation | §5.2 | `ProcessPoolGeneration`, `GenerationReaper`, `ShutdownReport` | T41, T40, T42 | Alternativa A/B da decidere dal maintainer; verifica pendente |
| B4 — Prova rilascio Manager | §5.3 | `ProcessPoolGeneration`, `ShutdownReport` | T40, T41, T42, T43 | Progetto definito; limiti API documentati; verifica pendente |

## 11. Alternative progettuali e decisioni richieste al maintainer

1. **B3 escalation Manager:** scegliere Alternativa A (accettare escalation solo per Manager, dopo verifica nessun worker usa IPC) o Alternativa B (evitare escalation, `RETAINED` se Manager non termina regolarmente). Nessuna scelta autonoma.
2. **Default shutdown transitorio:** confermare `shutdown(timeout=0.0)` + `shutdown_and_drain(timeout)` oppure indicare valore diverso. Confermare che `main.do_shutdown()` resti invariato in Fase 1.
3. **Retention:** confermare limiti provvisori (1024 tombstone, 10 minuti, clock iniettabile, nessun risultato/callback/traceback nel tombstone) o fornire valori diversi.
4. **Daemon:** confermare che Fase 1 applichi solo policy/report senza modificare i call site TTS/history/clipboard.
5. **Migrazione test:** confermare aggiornamento test che usano privati/stringhe exact, con coverage comportamentale equivalente e nessuna rimozione di garanzie.
6. **Deadline inizializzazione Manager:** confermare valore/provisionamento del caller deadline e politica abandon/rollback.

## 12. Rischi residui

| Rischio | Classe | Mitigazione / stato |
|---|---|---|
| Deadlock lock/init/reaper | Risolto progettualmente (ordine lock, bounded, timeout) | Aperto fino a test concorrenti |
| Manager creation non interrompibile | Dipendente da API/limiti Python | Caller deadline, attempt ownership, `RETAINED`/`BLOCKED`; nessun kill |
| Terminazione worker non verificabile | Dipendente da API/limiti Python | Nessun `CLEAN` falso; `RETAINED`/report; reaper/retry |
| Callback `STARTED` bloccata | Dipendente da codice utente/GTK | Non soppressa; report `BLOCKED`/`DEGRADED`; wrapper `try/finally` |
| Retention memory/TTL | Progettato bounded; soglie da confermare | Aperto a conferma maxlen/TTL/contenuto |
| Daemon che modifica risorse | Dipendente da call site/Fase 4–5 | Policy/report/BLOCKED-DEGRADED; call site non modificati in Fase 1 |
| Broken pool recovery su piattaforma/spawn | Dipendente da runtime/ambiente | Test reali spawn, fallback fake per logica |
| Test privati/stringhe exact | Soggetto a decisione maintainer | Migrazione con coverage equivalente |
| Default shutdown/main ignora report | Soggetto a decisione maintainer | Raccomandazione 0.0 + drain esplicito + log; Fase 5 |
| Ambiente senza runtime | Dipendente da ambiente | Nessuna verifica dinamica; Gate 1 parziale/bloccato con evidenze mancanti |
| Sovrapposizione PR #648 | Risolto per perimetro (file non toccati) | Aperto se l'implementazione estende file esterni; allora stop/proposta |

## 13. Gate finale — stop

Fermarsi qui. Non implementare. Non creare branch. Non effettuare checkout. Non modificare repository o PR. Attendere la valutazione del maintainer.

Le autorizzazioni future restano distinte e non concesse da questo incarico: creazione branch da `origin/feature` @ `cb079b0b`, implementazione Fase 1, commit locali, push, operazioni sulle PR.