# Stateful Agent Workflow Platform — solution design

**Status:** revidiran predlog za implementaciju; platforma još nije izgrađena.  
**Revizija:** 2, 2026-09-17.  
**Repo za prvi korak:** `~/jobscout`.  
**Prvi proizvod:** pouzdana analiza oglasa i odobravanje nacrta aplikacije.  
**Drugi proizvod:** procurement/compliance review sa istim runtime komponentama.

## 1. Šta postoji i šta je popravljeno u ovom predlogu

Pregled zasnovan na lokalnom kodu, ne samo na README-u:

| Postoji | Dokaz | Granica trenutne implementacije |
|---|---|---|
| Ekstrakcija i CV matching | `jobscout/analyzer.py`, `analyze()` | Dva sinhrona koraka; rezultat extraction-a se ne čuva zasebno |
| Pydantic output modeli | `JobPosting` i `MatchResult` | `score` ima opis 0–100, ali nema `ge/le` ograničenja; više kategorija je slobodan string |
| API i CLI | `api.py`, `cli.py` | `POST /jobs` izvršava analizu tokom requesta |
| SQLite i zbir troška | `db.py` | Poslovna evidencija; nije checkpoint store ni durable queue |
| Retry u CLI backendu | `_cli_complete()` i `_structured()` | Do 4 pokušaja poziva × 3 pokušaja JSON ekstrakcije; nema zajedničkog durable budžeta |
| Golden eval runner | `evals/run_eval.py` | Koristi stvarni model i podrazumevano lokalni CV; nije offline workflow test |
| DB/scraper unit testovi | `tests/test_db.py`, `tests/test_scraper.py` | 7 test funkcija; ne proveravaju crash/resume, approval ili tools |

U repozitorijumu postoje nekomitovane korisničke izmene. Prva implementacija mora da radi na zatečenom kodu i da ih sačuva. Ova revizija menja dokumentaciju, ne runtime.

Najvažniji nalazi pregleda:

| Nedostatak prvog predloga | Korekcija |
|---|---|
| Implicitno obećanje „exactly once” | At-least-once izvršavanje; idempotentni efekti samo uz potvrđen contract primaoca |
| API je mogao direktno da nastavi graf | API upisuje komandu, jedino worker izvršava graf |
| Odobravanje pre generisanja sadržaja | Approval se vezuje za konkretan artifact, argumente, cilj i verziju |
| Queue, domain DB i checkpoint delovali atomski | Precizirane transakcije i recovery između odvojenih upisa |
| Istek lease-a tumačen kao dokaz da je worker mrtav | Prvo jedan aktivni worker; multi-worker tek uz testirano fencing rešenje |
| Retry petlje mogle da se umnožavaju | Jedan owner retry politike i trajni brojači pokušaja |
| Nije bilo jasnog prvog deliverable-a | P0: offline API → durable worker → extract → match → restart → rezultat |
| Procurement/Revit ostali usputno pomenuti | Procurement dobija konkretan drugi scenario; Revit ostaje zasebna integracija |

## 2. Opseg i proizvodna odluka

**Radna odluka:** graditi inkrementalno u JobScout repozitorijumu. To nadograđuje postojeći Python/FastAPI kod i daje stvarni prvi use case. Izdvajanje runtime-a u samostalni paket dolazi tek kada JobScout i procurement pokažu koje su komponente zaista zajedničke.

Prvi završeni portfolio demo:

1. Korisnik unese tekst oglasa i odabere verziju CV-ja.
2. API vrati `202` i identifikator procesa.
3. Worker izvrši ekstrakciju, pronalazi CV dokaze i izračuna preporuku.
4. Sistem generiše nacrt, proveri pravila i prikaže sadržaj za odobrenje.
5. Čovek odobri tačno određeni nacrt.
6. Alat kreira taj nacrt u lokalnom sandbox servisu.
7. Restart procesa i simulirani gubitak odgovora ne proizvode drugi nacrt.
8. Timeline objašnjava korake, pokušaje, odluku čoveka i konačan ishod.

MVP koristi jedan korisnički prostor, jedan aktivni worker, sekvencijalni graf i polling API-ja. Multi-tenant SaaS, automatsko slanje prijava, A2A i generički workflow builder su van prvog scope-a.

Procurement procena je decision support nad demonstracionim pravilima. Poslovni vlasnik naknadno definiše realne kriterijume; LLM output sam po sebi ne predstavlja potvrdu usklađenosti.

## 3. Arhitektonske odluke

Paradigma: **modularni monolit sa trajnim state graph-om**, zasebnim API i worker procesom i adapterima prema modelima i alatima.

| ID | Binds | Prevents | Rule |
|---|---|---|---|
| AD-1 | Kontrola toka | Proizvoljno preskakanje policy/approval koraka | Sekvencijalni LangGraph definiše dozvoljene prelaze; LLM daje podatke i predloge |
| AD-2 | Vlasništvo nad podacima | Checkpoint kao poslovna baza | Graph upravlja izvršnim state-om; domenske tabele čuvaju poslovne rezultate i kontrolne komande |
| AD-3 | Identitet | Novi side effect pri retry-ju | `run_id` i `thread_id` ostaju isti kroz retry/resume; `attempt_id` se menja; `action_id` označava logičku mutaciju |
| AD-4 | Ljudska odluka | Approval za drugačiji sadržaj | Odluka je vezana za action hash, artifact version, approver, interrupt i rok važenja |
| AD-5 | Tool gateway | Zaobilaženje autorizacije | Adapter prima validirane argumente i trusted actor context; ponovo proverava policy pre dispatch-a |
| AD-6 | Retry | Umnožavanje pokušaja | Jedan application retry owner; trajni budžet obuhvata SDK, node i worker pokušaje |
| AD-7 | Audit | Nepovezana ili duplirana poslovna evidencija | Domain tranzicija i njen audit event dele transakciju; unique event key deduplikuje replay |
| AD-8 | Background izvršavanje | Izgubljen posao posle HTTP odgovora | API atomski upisuje run + command + audit; jedino worker poziva graf |
| AD-9 | Konkurentnost | Dva pisca istog checkpoint threada | P0/P1: jedan worker za bazu uz OS lock; distribuirani takeover je poseban release gate |
| AD-10 | Verzije i ulazi | Resume nad promenjenim CV-jem ili promptom | Run pin-uje workflow, schema, prompt, model config, policy i input snapshot verzije |

### Stack i alternative

| Izbor | Razlog | Trade-off |
|---|---|---|
| Postojeći Python/FastAPI/Pydantic | Direktna nadogradnja postojećeg koda | Potrebno razdvojiti HTTP lifetime od rada agenta |
| LangGraph OSS | Eksplicitan state graph, checkpoint i interrupt | Aplikacija i dalje implementira scheduling, autorizaciju i side-effect recovery |
| SQLite za P0/P1 | Jednostavan lokalni restart demo | Podržan jedan aktivni worker na lokalnom disku; nije distributed queue |
| PostgreSQL za P2 | Transakcije, operativni alati i shared storage | Zahteva migracije, restore test i proveru koordinacije workera |
| DB command tabela kao prvi queue | Run i komanda nastaju u jednoj transakciji | Napredni scheduling nije cilj; Redis/Celery nisu potrebni za P0 |
| Typed OpenAPI sandbox za P1 | Lako se proveravaju idempotency i gubitak odgovora | MCP interoperabilnost se dokazuje dodatnim transport testom u P2 |

Temporal je kandidat ako kasnije dominiraju složeni timeri, veliki broj dugotrajnih procesa i operativni zahtevi za orchestration. Ne uvoditi dva workflow engine-a u prvi proizvod. LangGraph izbor ovde potiče iz traženog graph/HITL demonstratora.

## 4. Komponente i granice

~~~mermaid
flowchart LR
    UI["CLI / review UI"] --> API["FastAPI"]
    API --> DB[("Domain DB: runs, commands, approvals, audit")]
    W["Worker + recovery scanner"] --> DB
    W --> G["LangGraph"]
    G --> CP[("Checkpoint store")]
    G --> R["Domain repositories"]
    R --> DB
    G --> L["LLM adapter"]
    G --> T["Tool gateway"]
    T --> S["Sandbox OpenAPI / MCP"]
    W --> O["Logs, traces, metrics"]
~~~

API nema putanju za direktno `graph.invoke` ili `Command(resume=...)`. Resume se zakazuje isto kao start. GET status endpoint čita projekciju; privileged diagnostics može čitati checkpoint preko checkpointer API-ja, bez direktnog SQL vezivanja za njegov interni format.

P0 koristi odvojene fajlove `workflow.sqlite3` i `checkpoints.sqlite3` u task-specific data direktorijumu. Postojeći `jobscout.db` ostaje legacy evidencija. Novi run ima sopstveni ID; tek kasnija eksplicitna integracija može da objavi rezultat u legacy tabelu. Nema tihog prepisivanja postojećih analiza.

## 5. Workflow i odobravanje sadržaja

P0 graf je samo `extract → match → persist_result` nad prethodno sačuvanim tekstom i CV snapshotom.

P1 proširuje tok:

~~~mermaid
flowchart TD
    A["Input snapshots"] --> B["Extract + schema validation"]
    B --> C["Retrieve CV evidence"]
    C --> D["Match + evidence validation"]
    D --> E["Generate draft artifact"]
    E --> F["Deterministic policy gate"]
    F -->|blocked| X["Finalize: policy_blocked"]
    F -->|needs input| I["Interrupt: clarification"]
    I -->|new immutable input revision| C
    F -->|reviewable| P["Persist action proposal"]
    P --> H["Interrupt: approve exact artifact"]
    H -->|reject| N["Finalize: rejected"]
    H -->|approve| V["Revalidate approval and policy"]
    V --> T["Dispatch idempotent sandbox tool"]
    T -->|confirmed| Z["Finalize result"]
    T -->|ambiguous| U["Interrupt: reconcile external outcome"]
    U -->|verified outcome| Z
    U -->|proven not executed and approval valid| T
~~~

LLM generisanje mora da završi pre approvala. Lokalno čuvanje internog artifact-a je deo workflowa; objavljivanje u sandbox tracker je odobrena mutacija.

`blocked` je završni policy ishod. `high risk` može zahtevati review i nije automatski isto što i zabrana. Human clarification, action approval i reconciliation imaju različite payload schema-e i endpoint-e.

## 6. Identitet i state contract

Termin `run` ovde znači ceo poslovni proces, uključujući ljudske pauze. Jedan run ima jedan LangGraph thread; broj worker pokušaja može biti veći od jedan.

| Polje | Pravilo |
|---|---|
| `run_id` | Server-generated UUID; ostaje stabilan do završetka |
| `thread_id` | Server-generated UUID; unique i 1:1 sa run-om u MVP-u |
| `attempt_id` | Novi identifikator svakog worker pokušaja |
| `command_id` | Start, retry, decision ili cancel komanda; može biti ponovo dostavljena |
| `action_id` | Stabilan ID konkretne mutacije; nije izveden iz attempt-a |
| `idempotency_key` | Vezan za owner + action + target; ne menja se pri transport retry-ju |
| `parent_run_id` | Nova analiza ili sandbox replay upućuje na izvorni run |

Checkpoint state sadrži tipizirane rezultate ili reference:

~~~text
WorkflowState
  run_id, thread_id
  state_schema_version, workflow_version
  input_revision, input_snapshot_ids
  posting, evidence_by_requirement
  match_result, policy_result
  draft_artifact_id, action_id
  human_request_id, consumed_decision_id
  tool_result_ref, final_result_ref, outcome
~~~

Modeli na granicama koriste Pydantic validaciju; interni graph može koristiti `TypedDict`. `TypedDict` sam po sebi nije runtime validator. Sekvencijalni node-ovi vraćaju eksplicitne delte. Rezultati se zamenjuju ili spajaju po stabilnom ID-u; nema append liste koja pri replay-u proizvodi duplikate.

`checkpoint_id` dolazi iz checkpointer metadata i čuva se u run projekciji/approval binding-u. Ne pokušavati da node unapred upiše ID checkpointa koji tek treba da nastane.

Scheduler `status`, retry counters, finansijski budžet i cancel zahtev žive u domain DB-u, izvan state-a koji može biti replay-ovan. CV, oglas, politika i vreme relevantno za pravila imaju immutable snapshot; resume ne čita samovoljno novi sadržaj istog fajla.

## 7. Lifecycle i dozvoljene tranzicije

| Status | Značenje | Dozvoljen nastavak |
|---|---|---|
| `queued` | Komanda je trajno prihvaćena | Worker claim → `running` |
| `running` | Aktivno izvršavanje ili recovery | waiting, retry_scheduled, completed, failed, cancelled |
| `retry_scheduled` | Sledeći pokušaj ima `available_at` | Worker claim po isteku odlaganja |
| `waiting_for_human` | Postoji potvrđen interrupt i aktivan request | Validna odluka → queued; expiry/cancel → cancelled |
| `completed` | Trajan final result, terminal checkpoint i completion audit | Nema resume; nova analiza je novi run |
| `failed` | Definitivan neuspeh ili iscrpljen budžet | Eksplicitni retry samo ako je označen `retryable` i bez promene ulaza |
| `cancelled` | Nema daljih automatskih efekata | Nema resume |

`outcome` odvojeno opisuje `analyzed`, `draft_created`, `rejected` ili `policy_blocked`. Ljudsko odbijanje je uspešno obrađen poslovni ishod, a ne runtime exception.

`cancel_requested_at` može postojati dok je run još running. Cancel zaustavlja sledeći dispatch; ne može povući HTTP zahtev koji je već poslat. Nepoznat rezultat tekuće mutacije mora prvo da se reconciliše. Ako je efekat već nastao, audit ga beleži i konačan rezultat to eksplicitno pokazuje.

## 8. Trajnost, transakcije i restart

LangGraph čuva state na granicama super-step-ova; za sekvencijalni graf to daje prirodne checkpoint tačke. P0 bira `durability="sync"` na podržanoj, testiranoj verziji. Ovo ne pravi zajedničku transakciju sa LLM-om ili spoljnim servisom. [LangGraph checkpointers](https://docs.langchain.com/oss/python/langgraph/checkpointers)

### Upisi koje zaista možemo učiniti atomskim

| Operacija | Jedna domain transakcija |
|---|---|
| Kreiranje procesa | run + input snapshots + start command + audit + HTTP idempotency receipt |
| Prihvatanje ljudske odluke | decision + request status/version + resume command + audit |
| Rezultat node-a | validated step result + poznati usage + node completion audit |
| Rezultat lokalnog alata | tool receipt + output reference + audit |
| Završetak procesa | completion projection + command consumed + completion audit, nakon potvrde terminal checkpointa |

LLM/HTTP pozivi se nikad ne drže unutar duge DB transakcije. Checkpointer koristi zasebnu transakciju; činjenica da P2 koristi isti Postgres server ne menja to pravilo.

### Recovery protokol

1. Pre poziva modela upiši attempt i rezerviši budžet.
2. Posle validacije sačuvaj `step_result` pod ključem `(run, node, input_revision, node_version)`, zajedno sa poznatim usage-om i auditom.
3. Node vraća referencu/rezultat, zatim runtime čuva checkpoint.
4. Ako proces padne između koraka 2 i 3, ponovljeni node učita sačuvan rezultat.
5. Ako proces padne posle eksternog odgovora, ali pre lokalnog upisa, output može biti izgubljen. LLM poziv tada može da se ponovi i ponovo naplati. Trošak bez receipt-a je `unknown`, ne nula.
6. Finalizer upisuje final result idempotentno. Worker tek posle terminal checkpointa označava run kao completed.
7. Startup scanner usklađuje nedovršene komande sa checkpointom: terminal → završi projekciju; interrupt → materijalizuj human request; runnable → nastavi; nedostajući početni checkpoint → kreni od sačuvanog inputa.

Resume posle greške koristi postojeći thread i nastavak checkpointa, tipično `invoke(None, config)`. Ljudski interrupt se nastavlja kroz `Command(resume=...)`. Node sa interruptom se pri nastavku izvršava od početka; kod pre njega mora biti replay-safe. Contract spike proverava ovo na zaključanoj verziji. [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)

Kod gubitka potvrde za resume komandu worker proverava pending interrupt, `consumed_decision_id` i checkpoint pre ponovne dostave. Ako je graph već prešao approval korak, nastavlja bez ponovnog slanja iste odluke novom interruptu. Ne koristiti generički „resume sa poslednjim boolean-om”.

### Worker ownership

P0/P1 worker drži ekskluzivan OS lock za canonical DB path tokom celog životnog veka. Drugi worker se odbija pre pristupa grafu. Lock važi za lokalni disk i jedan host; NFS i kopije baze na drugom hostu nisu podržane. Restart novog procesa radi recovery tek nakon sticanja lock-a.

Heartbeat služi dijagnostici. Istek timestamp-a nije dozvola da se preuzme rad živog procesa.

P2 bazni deployment takođe ima jedan aktivni worker. Pre omogućavanja više workera potrebni su atomic claim, per-thread serialization i fencing za **svaki** domain i checkpoint upis, uključujući `put_writes`. Sama lease kolona ili advisory lock uz nezavisnu checkpoint konekciju ne dokazuje ovu garanciju. Gate je test: stari worker se odmrzne posle takeover-a i ne može ništa da upiše niti da pokrene novi efekat.

## 9. Tools i nepoznat ishod poziva

Alat se registruje sa input/output modelima, verzijom, timeoutom, dozvoljenim ulogama i eksplicitnim contractom primaoca:

~~~text
ToolSpec
  name, version, input_schema, output_schema
  risk_class, required_roles, requires_approval
  target_identity, timeout_seconds
  supports_idempotency, supports_status_lookup
  idempotency_retention_seconds
~~~

Transport `MCP` ili `OpenAPI` sam po sebi ne garantuje idempotency.

Dispatch protokol:

1. Proveri actor, trenutno pravilo, cancellation i approval binding.
2. Atomski rezerviši invocation sa unique `(owner_id, action_id)` i input hashom.
3. Pošalji stabilan idempotency key primaocu koji ga zaista podržava.
4. Sačuvaj potvrđeni odgovor i reference pre završetka node-a.
5. Replay sa istim key-em i hashom koristi postojeći rezultat; isti key sa drugim argumentima je konflikt.
6. Timeout, loše formatiran success odgovor ili pad posle dispatch-a znače `outcome_unknown` za mutaciju. Ne prelaziti automatski na drugi provider.
7. Prvo proveri stanje kod primaoca. Ponovi samo ako je potvrđeno da efekat nije nastao ili recipient contract bezbedno deduplikuje unutar važećeg retention prozora. U ostalim slučajevima reconciliation request.

Sandbox servis mora da ima sopstvenu trajnu tabelu idempotency ključeva: pamćenje samo u gateway-u ne pokriva pad između efekta i potvrde. Provider reference pomaže proveri, ali sama ne sprečava duplikat.

Za ovaj contract možemo testirati **jedan poslovni efekat uz više transport pokušaja**. Ne tvrdimo exactly-once izvršavanje svakog node-a, LLM poziva ili proizvoljnog eksternog API-ja.

## 10. Human-in-the-loop contract

P1 koristi trajni predlog akcije pre interrupta. Worker objavljuje human request tek kada proveri da odgovarajući interrupt postoji u checkpointu; startup scanner može ponoviti isti upis po unique request key-u.

Approval obuhvata:

- `approval_id`, `run_id`, `interrupt_id` i checkpoint ID pri izdavanju;
- `action_id`, tool/version i target identity;
- hash kanonskog payload-a, artifact ID/version i input revision;
- policy verziju, `expires_at`, authenticated approver i decision reason.

UI prikazuje stvarni nacrt i odredište, a ne samo naziv alata. Mutation gateway ponovo proverava binding. Promena sadržaja, cilja ili relevantne politike invalidira staro odobrenje i zahteva novi request.

P0 nema approval endpoint. P1 ima principal-based autorizaciju: `viewer` čita, `operator` kreira/retry/cancel, `approver` odlučuje u svom workspace-u. Lokalni demonstrator može jednoj osobi dodeliti obe uloge, ali zapisuje koja je uloga korišćena. Actor i owner ne dolaze iz LLM-a niti iz proizvoljnog request body-ja.

Podrazumevani demo rok je 24 h, konfigurabilan. Recovery scanner po isteku otkazuje request/run i beleži razlog. Dupla identična odluka sa istim request key-em vraća isti receipt; suprotna odluka ili stara verzija vraća `409`. Clarification i reconciliation odluke imaju odvojene validatore i ne daju implicitno pravo na mutation.

## 11. Domain schema i ograničenja

Ovo su obavezni contract elementi, ne konačan SQL:

| Tabela | Ključne kolone i constraints | Faza |
|---|---|---|
| `workflow_runs` | PK id; unique thread_id; owner; status/outcome; sve pin-ovane verzije; input_revision; checkpoint_ref; cancel_requested_at; timestamps | P0 |
| `workflow_commands` | PK id; run FK; kind; payload; unique dedupe_key; available_at; processing/consumed marker | P0 |
| `request_receipts` | unique(owner, route, idempotency_key); body_hash; response reference | P0 |
| `input_snapshots` | PK id; owner; immutable content/content_hash; kind; version; bounded size | P0 |
| `step_results` | unique(run, node, input_revision, node_version); validated output; output_hash | P0 |
| `call_attempts` | PK attempt; run/node; status; reserved budget; provider request ID; nullable usage/cost | P0 |
| `workflow_results` | unique(run); structured result; outcome; artifact refs | P0 |
| `audit_events` | unique(run, sequence_no), unique(event_key); actor; event_type; redacted payload; timestamp | P0 |
| `human_requests` | unique(run, request_key); kind; status; binding; version; expiry; decision reference | P1 |
| `human_decisions` | PK id; request FK; actor; decision; reason; payload_hash; immutable | P1 |
| `artifacts` | PK id; run; version; content_hash; body/storage reference | P1 |
| `tool_invocations` | unique(owner, action_id); idempotency_key; target; input_hash; status; output/provider refs | P1 |

Foreign keys su uključeni i u SQLite-u. Migracije imaju verzije i test nad praznom bazom i fixture-om prethodne šeme. `CREATE TABLE IF NOT EXISTS` nije zamena za schema migracije.

`step_results` je run-scoped recovery evidencija, ne deljeni semantic cache. Promena inputa dobija novu revision i nove validacije; promena kompletnog oglasa/CV-ja nakon analize otvara novi run. Testovi i demo koriste posebne baze i sintetički CV.

Ako se u P2 uvede broker ili slanje notifikacija, transactional outbox se piše zajedno sa domain promenom. Broker delivery može da se ponovi; consumer koristi inbox dedupe. P0 ne zavisi od posebnog brokera.

## 12. API i kompatibilnost

| Endpoint | Contract | Faza |
|---|---|---|
| `POST /runs` | Tekst + immutable CV snapshot; required Idempotency-Key; `202` i Location | P0 |
| `GET /runs/{id}` | Status, outcome, current node, redacted error, timestamps | P0 |
| `GET /runs/{id}/result` | Trajan rezultat samo kad je completed; inače `409` | P0 |
| `GET /runs/{id}/events?after=...` | Owner-scoped audit timeline, cursor pagination | P0 |
| `POST /runs/{id}/retry` | Samo eksplicitno retryable failed run, isti input/verzije, auditovan bounded pokušaj | P0 |
| `POST /runs/{id}/cancel` | Trajno prihvatanje zahteva; `202` nije garancija da je in-flight efekat poništen | P0 |
| `GET /runs/{id}/requests` | Human request sa redacted preview-em i binding-om | P1 |
| `POST /runs/{id}/approvals/{request_id}/decision` | Approve/reject + expected request version + Idempotency-Key | P1 |
| `POST /runs/{id}/clarifications/{request_id}/response` | Nova bounded input revision, ponovno evidence/policy proveravanje | P1 |
| `POST /runs/{id}/reconciliations/{request_id}/resolution` | Verified provider receipt ili eksplicitno unresolved; operator-only | P1 |

`POST /runs` koristi server-defined workflow/policy registry; običan korisnik ne može da isključi approval slanjem proizvoljnih policy parametara. Identičan HTTP key + body vraća isti receipt/run, promenjen body sa istim key-em daje `409`.

Predloženi request oblik P0:

~~~json
{
  "workflow": "job_analysis_v1",
  "posting_text": "Synthetic job posting...",
  "cv_text": "Synthetic candidate CV..."
}
~~~

P0 prihvata bounded `posting_text` i `cv_text` i snapshotuje oba u istoj create transakciji. Demo komanda učitava sintetičke fixture-e; nema automatskog učitavanja privatnog `profile/cv.md` za demo ili testove. Pozivanje preko postojećeg `cv_snapshot_id` je kasnija API nadogradnja.

`POST /jobs` i postojeće CLI komande zadržavaju ponašanje tokom P0. Novi workflow se koristi kroz `/runs` i novu CLI komandu; prelazak starih entrypoint-a je poseban migration korak. Nema javnog raw checkpoint/state dump endpoint-a.

## 13. Retry, fallback i budžet

Novi workflow adapter izvršava **jedan** provider pokušaj. Existing CLI retry petlje se ne obavijaju novim retry petljama; refaktor zadržava legacy ponašanje, a novom runner-u izlaže single-attempt path. SDK retries se eksplicitno usklađuju/isključuju za taj path.

| Greška | Ponašanje |
|---|---|
| Read/LLM transient 429/503 | Bounded backoff + jitter, Retry-After uz gornju granicu |
| Schema invalid | Jedan repair pokušaj sa validacionim greškama, u istom ukupnom budžetu |
| Invalid input/auth | Bez automatskog retry-ja; actionable failed reason |
| Mutation timeout/invalid response | Reconciliation po odeljku 9 |
| Policy blocked | Završni blocked outcome; approval ne zaobilazi hard block |
| Prazan retrieval/ambiguous currency | Clarification ili needs-review, nikad izmišljeni dokaz |
| Budžet iscrpljen | Failed/manual decision; restart ne resetuje limit |

Početni **demo parametri**, ne performance obećanja: max 3 transport pokušaja po node-u; jedan od njih sme biti schema repair; max 8 ukupnih LLM zahteva za P1 run; max 2 clarification runde; 60 s timeout po model pozivu; max 10 min aktivnog vremena; input tekst do 200 KB. P0 koristi samo extraction/match i njegove testove. Graph ima dodatni recursion limit.

Odlaganja se čuvaju kao `available_at` i retry komanda; worker ne spava minutima nad jednim run-om. Interrupt nije retryable exception. Ne mešati nativni LangGraph `RetryPolicy` sa scheduler retry-jem bez dokazano zajedničkog limita.

Realni provider je opt-in. Njegov cenovnik/model ID se proveravaju u trenutku integracije; nepoznata cena nije nula niti cena drugog modela. Budget reservation i attempt evidencija preživljavaju pad procesa. Cross-provider fallback za LLM zahteva kompatibilnu schema-u, data policy i evidenciju modela; ne ulazi u P0.

## 14. Evidence, scoring i bezbednost

Match i compliance zaključci referenciraju `requirement_id`, `document_id`, version/hash i tačan pasus ili span. Odvojiti doslovni citat od modelovog sažetka. Validator proverava da citat postoji u snapshotu; modelov „confidence” nije dokaz tačnosti.

Za JobScout odvojiti fit preporuku od policy pravila. Primer korisnikovog pravila: UAE minimum 10.000 AED. Currency i period moraju biti eksplicitni; `$` se ne tumači kao AED, a nepoznat period/valuta vodi u review. Nepoznatu platu ne tretirati kao dokaz da je prag ispunjen. Policy snapshot dokumentuje izabranu osnovicu poređenja pre automatizovanog odbacivanja.

P0 sluša na loopback-u i radi sa sintetičkim inputom. P1 hosted demo zahteva autentifikaciju i proveru ownership-a na svakom endpoint-u, uključujući events/artifacts. Nema nepouzdanog owner ID-a u body-ju.

Spoljni dokumenti su podaci. Policy/gateway ograničava efekte čak i kad prompt injection utiče na predlog modela. Test ne obećava da injection nikada neće biti generisan; dokazuje da nedozvoljeni predlog ne može izazvati efekat.

URL/PDF intake dolazi posle text MVP-a: egress allowlist, private/link-local blokada, provera svakog redirecta, download/parse limiti i timeout. Tool rezultati takođe ostaju untrusted data. Secrets ostaju u adapter runtime konfiguraciji, van checkpointa i logova.

## 15. Procurement i Revit proširenje

Procurement je drugi konkretan workflow u P3:

| Korak | Input/output |
|---|---|
| Tender intake | Sintetički tender + versioned policy dokument |
| Requirement extraction | Obavezni uslovi sa source span-ovima |
| Evidence retrieval | Sertifikati, reference dobavljača i rokovi važenja |
| Deterministic checks | pass/fail/unknown po uslovu |
| Risk report | Nalazi, citations, coverage, hard blockers |
| Human review | Odobri konkretan review paket |
| Sandbox tool | Kreiraj procurement review case; bez kupovine ili slanja ponude |

Primer fixture-a: važeći sertifikat je obavezan, dva relevantna projekta su poželjna, datum isteka se poredi sa pin-ovanim datumom procene. LLM izvlači tvrdnje; kod računa provere.

Demo risk rubric: svaki kriterijum ima unapred zadatu težinu; pass=0, unknown=0.5, fail=1. `risk_index = round(100 * sum(weight * severity) / sum(weight))`, uz nenulti zbir težina. Hard mandatory fail daje blocked bez obzira na prosek; mandatory unknown zahteva clarification. Prikazati i coverage procenat. Index nije verovatnoća pravnog/finansijskog gubitka; težine su sintetičke i verzionisane.

Zajednički delovi sa JobScout-om: run/command lifecycle, checkpoint recovery, approval binding, tool gateway i audit. Posebni delovi: schema-e, prompts, evidence retrieval, scoring i policy pravila.

Revit repo nije identifikovan u prethodnoj ograničenoj pretrazi; to nije dokaz da ne postoji. Pre integracije pronaći konkretan repo i API contract. Kandidat je read-only model review preko bridge-a, sa dokument version i element ID dokazima. Upis issue-ja ili izmena modela zahteva poseban odobren action. Ovaj plan ne tvrdi da je Revit bridge već implementiran.

## 16. Observability, operacije i verzije

Audit timeline je domenska evidencija. Tracing je operativna dijagnostika. Novi worker attempt može imati novi trace uz link na prethodni; `run_id` je trajna korelacija. Ne držati jedan otvoren span tokom višednevnog approvala.

Minimalne metrike: queue age, active/waiting/failed run count, attempts per node, recovery time, tool outcome_unknown count, known/unknown cost i approval latency. IDs pripadaju logovima/traces, ne high-cardinality metric labels.

Audit je append-only na aplikativnoj granici. Payload hash sam ne dokazuje zaštitu od administratora koji može izmeniti i payload i hash. P2 ograničava DB privileges i definiše backup/export; WORM storage ili kriptografsko potpisivanje su posebna potreba, ne postojeća garancija.

P2 deployment: API + worker iz iste versioned image, PostgreSQL, sandbox tool service i opcioni trace collector. Dev/test/demo imaju odvojene secrets i baze. Health razlikuje process liveness, DB readiness i poslednji worker heartbeat.

Recovery runbook mora pokriti orphan command, interrupted approval, unknown tool outcome i DB restore. Za SQLite backup koristiti konzistentan backup mehanizam, ne samo kopiranje živog WAL DB fajla. Pri restore-u checkpointa i domain podataka pomiriti receipts sa spoljnim sandbox stanjem pre novih mutacija.

Deployment ostavlja staru workflow definiciju dostupnom dok postoje aktivni run-ovi te verzije. Ako je nema, resume je blokiran jasnom greškom; ne reinterpretira se stari checkpoint novim grafom. Migracije imaju upgrade i rollback/restore plan. Otkazivanje/suspendovanje je eksplicitno pre uklanjanja starih verzija.

Demo retention predlog: terminalni checkpointi/artifacts 30 dana, redigovan audit 90 dana. Waiting/running podaci se ne brišu automatski. Pre realnih korisnika vlasnik određuje retention i brisanje PII-ja.

## 17. Testovi koji dokazuju arhitekturu

Offline testovi koriste fake model i trajne test baze; eksterni integracioni i model eval testovi su posebno označeni i opt-in.

| ID | Scenario | Dokaz / acceptance |
|---|---|---|
| F01 | Dva ista POST-a, uključujući paralelna | Jedan run + start command; drugi payload sa istim key-em → 409 |
| F02 | API padne nakon commit-a pre odgovora | Ponovljen request vraća originalni receipt |
| F03 | Worker SIGKILL posle sačuvanog extraction-a | Novi proces završi match; durable fake counter pokazuje 1 extraction efekat |
| F04 | Pad između step result upisa i checkpointa | Node čita sačuvani rezultat, nema novog provider pokušaja |
| F05 | Pad posle provider odgovora pre lokalnog receipt-a | Test beleži mogući ponovni LLM poziv i unknown usage; ne tvrdi exactly once |
| F06 | Restart tokom retry odlaganja | available_at i limit pokušaja ostaju isti |
| F07 | Nevalidna schema nakon svih pokušaja | Definitivan failure u zadatom budžetu; nema beskonačne petlje |
| F08 | Pokretanje drugog workera | Odbijen pre graph write-a; restart posle smrti prvog radi recovery |
| F09 | DB nedostupna pri create/result commit-u | Nema lažnog 202/completed; oporavak koristi postojeće durable podatke |
| F10 | Terminal checkpoint postoji, projekcija kasni | Recovery završi status/audit bez ponovnog rada modela |
| F11 | Restart na approval interruptu | Isti predlog i jedan human request |
| F12 | Dve suprotne odluke ili stale artifact | Jedna odluka uspeva; druga → 409; promenjen sadržaj se ne izvršava |
| F13 | Approval istekao, pogrešna uloga ili owner | Nula tool efekata; odgovarajući audit |
| F14 | Sandbox upiše efekat pa prekine odgovor | Reconciliation nalazi isti receipt; tačno jedan artifact u sandbox DB-u |
| F15 | Tool bez dedupe/status contracta timeoutuje | outcome_unknown; nema automatskog retry/fallback mutation-a |
| F16 | Cancel se trka sa approval/dispatch | Nema nove mutacije posle prihvaćenog cancel-a; in-flight rezultat se razrešava |
| F17 | Dokument sadrži injection/tool instrukcije | Gateway odbija nedozvoljenu akciju čak i ako je model predloži |
| F18 | CV/prompt/workflow verzija se promeni | Stari run ostaje na snapshotu; unsupported verzija jasno blokirana |
| F19 | Shadow worker se vrati posle takeover-a | Gate pre multi-worker releasa: odbijeni stale domain i checkpoint upisi |
| F20 | Crash posle resume, pre command ack-a | Odluka se ne primenjuje na sledeći interrupt; nema duplog efekta |

F03/F04 su odvojeni testovi: checkpoint persistence i lokalni result recovery nisu ista granica. Brojanje poziva u memoriji ugašenog procesa nije dovoljan dokaz; koristiti trajni fake counter/receipt.

Golden eval dataset proširiti sintetičkim CV-jem, citation tačnošću, unsupported claim stopom i policy slučajevima. Svaka izmena prompta poredi se sa istim pin-ovanim baseline-om. Safety/policy testovi imaju zero-forbidden-effects kriterijum; model accuracy/cost/latency se mere pre određivanja realnog SLA.

## 18. Redosled implementacije i kriterijumi završetka

| Faza | Isporuči | Gate |
|---|---|---|
| P0 — durable analysis | Migracije, offline adapter, snapshots, DB commands, jedan worker, LangGraph extract/match/finalize, status/result/events/retry/cancel | F01–F10, F18; drugi proces nastavi crash-ovan run; postojeći testovi prolaze |
| P1 — approval + efekti | Evidence, draft artifact, policy, interrupt, role/owner checks, approval expiry, sandbox OpenAPI tool sa trajnim receipts | F11–F17, F20; approve/reject/restart/unknown-outcome demo |
| P2 — operativni demo | PostgreSQL profil, Compose, MCP contract test prema lokalnom serveru, observability, restore runbook, authenticated review UI | Isti recovery suite na Postgresu; MCP schema/auth/timeout testovi; nema tvrdnje multi-worker dok F19 ne prođe |
| P3 — drugi domen | Procurement fixture workflow i dokaz zajedničkih komponenti | Isti runtime, novi domen, tender→evidence→review→sandbox case |
| P4 — po potrebi | Revit bridge, A2A, multi-worker, izdvajanje paketa | Poseban discovery i dokazana potreba; F19 obavezan za distributed workers |

P0 uključuje kratak compatibility spike za izabrane LangGraph/checkpointer pakete, ali odmah zatim isporučuje funkcionalan vertikalni prolaz. Ne graditi privremeni „ceo analyzer kao jedan node” koji ne dokazuje resume između LLM koraka.

Nova arhitektura može izgledati ovako; zadržati module male dok se odgovornosti ne razdvoje prirodno:

~~~text
jobscout/
  api.py                       # legacy + /runs routing
  analyzer.py                  # legacy compatible functions
  workflows/
    state.py
    job_analysis.py
    service.py                 # API-facing domain commands
    repository.py              # transactional runs/commands/results/audit
    worker.py
    adapters.py                # model interface + offline implementation
  migrations/
tests/
  test_workflow_api.py
  test_workflow_recovery.py
  test_workflow_worker.py
  fixtures/
docs/
  STATEFUL_AGENT_SOLUTION_DESIGN.md
~~~

Approval/tool module granice dodati u P1. Tests ostaju na postojećem repository-level mestu. Novi runtime data i privatni inputi su gitignored.

## 19. Prvi zadatak za naredni chat

Implementirati **P0 do kraja** u ovom repozitorijumu. Nova ruta mora da obradi sintetički oglas bez API ključa, worker mora da sačuva međurezultat i drugi proces mora da završi run posle stvarnog prekida prvog.

Na kraju isporučiti kod, kompatibilan dependency lock, migracije, reproducibilne komande za start API-ja/workera/demo-a i izveštaj šta je provereno. P1–P4 ostaju sledeći rad.

## 20. Verzije i izvori

Ovo je arhitektonski contract, ne već testirana kombinacija dependency-ja. Pre dodavanja paketa proveriti Python compatibility sa postojećim `>=3.10`, izabrati i zaključati tačne verzije LangGraph i odgovarajućeg SQLite/Postgres checkpointer paketa. Sačuvati datum provere i rezultate spike-a. Ne oslanjati se na broj verzije iz stare konverzacije.

MCP versioning stranica na dan revizije označava `2026-07-28` kao current. To ne dokazuje da svaki Python SDK/server podržava tu reviziju: P2 bira eksplicitan, obostrano podržan protocol/SDK contract i proverava ga integracionim testom. MCP Tasks nije zamena za JobScout command queue. [MCP versioning](https://modelcontextprotocol.io/docs/2026-07-28/learn/versioning)

- [Postojeći JobScout README](../README.md)
- [LangGraph checkpoint i durability contract](https://docs.langchain.com/oss/python/langgraph/checkpointers)
- [LangGraph interrupt/resume contract](https://docs.langchain.com/oss/python/langgraph/interrupts)
- [LangGraph persistence overview](https://docs.langchain.com/oss/python/langgraph/persistence)
- [LangGraph package metadata za compatibility proveru](https://pypi.org/project/langgraph/)
- [EPAM oglas kao kontekst portfolio cilja](https://careers.epam.com/en/vacancy/senior-ai-engineer-agentic-ai-blt7aefhkrjf7ems2o0_en)

Odluke o transakcijama, worker ownership-u, budžetu i release gate-ovima su predlog ovog projekta. Linkovi objašnjavaju framework contract; ne predstavljaju dokaz da je predložena platforma već implementirana ili testirana.
