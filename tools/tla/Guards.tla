---------------------------- MODULE Guards ----------------------------
(* Hand-written outcome model for the calls tools/tla_extract.py maps.     *)
(*                                                                         *)
(* Every operator takes the world w and two continuations:                 *)
(*   Ok(w2, v)     the call returned v                                     *)
(*   Raise(w2, e)  the call raised exception class e                       *)
(* A disjunction of continuations is a nondeterministic outcome.           *)
(*                                                                         *)
(* Values are strings; Python None is "None". Other world slots:           *)
(*   env[k]    an os.environ value, or "unset"                             *)
(*   files[p]  [st, tags] for abstract path p. st: "absent" | "ok" (dict)  *)
(*             | "list" | "corrupt" (not JSON) | "unreadable" (EACCES).    *)
(*             tags: the keys of an "ok" document. Path "system" is a      *)
(*             system directory (writes set w.unsafe); "other" is any path *)
(*             the model does not name (temp files): its reads are free.   *)
(*   mem, db   one abstract cache key: "None" (absent), "keep" (no ttl),   *)
(*             "ttl", "expired", and for db also "corrupt".                *)
(*   bloom     whether the filter holds that key.                          *)
(*                                                                         *)
(* Abstractions (each a modeling choice, not a fact about the OS):         *)
(*   - open(p, "w") truncates first; a failed write leaves p torn.         *)
(*   - reading an existing file may fail transiently (EIO, EMFILE).        *)
(*   - a child process may re-run any reentrant entry (git hooks).         *)
(*   - "Overflow" / "LoopBound" are uncatchable pseudo-exceptions.         *)
EXTENDS Naturals, Sequences

NONE == "None"
UNSET == "unset"
SYSTEM == "system"
ANYPATH == "other"
Truthy(v) == v \notin {NONE, ""}

\* ── files ───────────────────────────────────────────────────────────────

Absent == [st |-> "absent", tags |-> {}]
Torn == [st |-> "corrupt", tags |-> {}]
Dict(tags) == [st |-> "ok", tags |-> tags]
\* Initial content of a named file: tags only in a readable or unreadable dict.
FileStart(T) ==
    {[st |-> s, tags |-> {}] : s \in {"absent", "list", "corrupt"}}
    \cup {[st |-> s, tags |-> t] : s \in {"ok", "unreadable"}, t \in SUBSET T}

\* open(p, mode): write mode truncates.
Open(w, p, write, Ok(_, _), Raise(_, _)) ==
    CASE p = ANYPATH                      -> Ok(w, p) \/ Raise(w, "OSError")
                                           \/ (~write /\ Raise(w, "FileNotFoundError"))
      [] write /\ p = SYSTEM            -> Ok([w EXCEPT !.unsafe = TRUE], p)
      [] w.files[p].st = "unreadable"   -> Raise(w, "PermissionError")
      [] write                          -> Ok([w EXCEPT !.files[p] = Torn], p)
                                           \/ Raise(w, "OSError")
      [] w.files[p].st = "absent"       -> Raise(w, "FileNotFoundError")
      [] OTHER                          -> Ok(w, p) \/ Raise(w, "OSError")

\* json.dump(doc, f) / f.write(text) into a handle open for writing.
Dump(w, d, f, Ok(_, _), Raise(_, _)) ==
    IF f = SYSTEM THEN Ok(w, NONE)
    ELSE Ok([w EXCEPT !.files[f] = d], NONE) \/ Raise(w, "OSError")

\* f.read(): the file's content.
FileRead(w, f, Ok(_, _), Raise(_, _)) == Ok(w, w.files[f]) \/ Raise(w, "OSError")

\* json.loads(text) / json.load(f).
Parse(w, d, Ok(_, _), Raise(_, _)) ==
    IF d.st = "corrupt" THEN Raise(w, "JSONDecodeError") ELSE Ok(w, d)
Load(w, f, Ok(_, _), Raise(_, _)) ==
    IF f = ANYPATH THEN Ok(w, Dict({})) \/ Ok(w, [st |-> "list", tags |-> {}])
                      \/ Raise(w, "JSONDecodeError")
    ELSE Parse(w, w.files[f], Ok, Raise)

\* Path(p).is_file()
Exists(w, p, Ok(_, _), Raise(_, _)) ==
    IF p = ANYPATH THEN Ok(w, TRUE) \/ Ok(w, FALSE) ELSE Ok(w, w.files[p].st # "absent")

\* Path(p).read_text()
ReadText(w, p, Ok(_, _), Raise(_, _)) ==
    CASE p = ANYPATH                      -> Ok(w, Dict({})) \/ Raise(w, "OSError")
      [] w.files[p].st = "absent"       -> Raise(w, "FileNotFoundError")
      [] w.files[p].st = "unreadable"   -> Raise(w, "PermissionError")
      [] OTHER                          -> Ok(w, w.files[p]) \/ Raise(w, "OSError")

\* Path(p).write_text(text): not atomic.
WriteText(w, p, d, Ok(_, _), Raise(_, _)) ==
    CASE p = SYSTEM                     -> Ok([w EXCEPT !.unsafe = TRUE], NONE)
      [] p # ANYPATH /\ w.files[p].st = "unreadable" -> Raise(w, "PermissionError")
      [] OTHER                          -> Ok([w EXCEPT !.files[p] = d], NONE)
                                           \/ Raise([w EXCEPT !.files[p] = Torn], "OSError")

\* os.replace(src, dst): all or nothing.
Replace(w, src, dst, Ok(_, _), Raise(_, _)) ==
    IF dst = SYSTEM THEN Ok([w EXCEPT !.unsafe = TRUE], NONE)
    ELSE Ok([w EXCEPT !.files[dst] = w.files[src], !.files[src] = Absent], NONE)
         \/ Raise(w, "OSError")

\* The path-safety predicate rejects exactly the system path.
SafePath(w, p, Ok(_, _), Raise(_, _)) == Ok(w, p # SYSTEM)

\* ── risk items (enforce gate) ───────────────────────────────────────────

\* A dict item's label: a known level, missing ("absent"), or anything else.
DictRisks == {"HIGH", "MEDIUM", "LOW", "UNKNOWN", "absent", "other"}
AnyRisks == DictRisks \cup {"nondict"}
\* A report: up to MaxItems labels (tools/tla_extract.py unrolls that many).
MaxItems == 3
Reports(D) == UNION {[1..n -> D] : n \in 0..MaxItems}
Range(s) == {s[i] : i \in DOMAIN s}
\* w.labels collects every label a report held, read by the gate or not.
Holding(w, s) == [w EXCEPT !.labels = @ \cup Range(s)]

\* risk_gate.run(...): dict items, or the diff file is unreadable.
Report(w, Ok(_, _), Raise(_, _)) ==
    \/ \E s \in Reports(DictRisks) : Ok(Holding(w, s), [kind |-> "list", items |-> s])
    \/ Raise(w, "OSError")

\* json.load of a report someone else wrote.
LoadItems(w, f, Ok(_, _), Raise(_, _)) ==
    \/ \E s \in Reports(AnyRisks) : Ok(Holding(w, s), [kind |-> "list", items |-> s])
    \/ Ok(w, [kind |-> "nonlist", items |-> <<>>])
    \/ Raise(w, "JSONDecodeError")

\* item.get(key[, default]) on an item with label r.
ItemGet(w, r, Ok(_, _), Raise(_, _)) ==
    IF r = "nondict" THEN Raise(w, "AttributeError") ELSE Ok(w, r)

\* A config lookup returning a bool.
Flag(w, Ok(_, _), Raise(_, _)) == Ok(w, TRUE) \/ Ok(w, FALSE)

\* ── work ────────────────────────────────────────────────────────────────

\* subprocess.run(...); check=True adds CalledProcessError. The extractor adds
\* the nested re-runs of reentrant entries next to this.
Child(w, check, Ok(_, _), Raise(_, _)) ==
    \/ Ok(w, "result")
    \/ Raise(w, "OSError")
    \/ (check /\ Raise(w, "CalledProcessError"))

MayFail(w, Ok(_, _), Raise(_, _)) == Ok(w, "result") \/ Raise(w, "RuntimeError")

\* ── cache (one abstract key) ────────────────────────────────────────────

\* expires_at of an entry or row state, and the state stored for an expiry.
Expiry(e) == IF e \in {"ttl", "expired"} THEN e ELSE NONE
Stored(e) == IF e = NONE THEN "keep" ELSE e

DbGet(w, Ok(_, _), Raise(_, _)) == Ok(w, w.db) \/ Raise(w, "OperationalError")

\* The value may not serialise (TypeError stands for the whole family).
DbPut(w, e, Ok(_, _), Raise(_, _)) ==
    \/ Ok([w EXCEPT !.db = Stored(e)], NONE)
    \/ Raise(w, "OperationalError")
    \/ Raise(w, "TypeError")

DbDel(w, Ok(_, _), Raise(_, _)) ==
    Ok([w EXCEPT !.db = NONE], NONE) \/ Raise(w, "OperationalError")

DbClear(w, Ok(_, _), Raise(_, _)) ==
    Ok([w EXCEPT !.db = NONE], NONE) \/ Raise(w, "OperationalError")

\* Deleting expired rows also drops the memory tier; a locked db deletes none.
DbExpire(w, Ok(_, _), Raise(_, _)) ==
    IF w.db = "expired" THEN Ok([w EXCEPT !.db = NONE, !.mem = NONE], "1") \/ Ok(w, "0")
    ELSE Ok(w, "0")

DbPrune(w, Ok(_, _), Raise(_, _)) ==
    \/ Ok(w, "0")
    \/ Ok([w EXCEPT !.db = NONE, !.mem = NONE], "1")
    \/ Raise(w, "OperationalError")

\* A corrupt row is evicted (unless the db is locked) and reads as SENTINEL.
DbDecode(w, raw, Ok(_, _), Raise(_, _)) ==
    IF raw = "corrupt" THEN Ok([w EXCEPT !.db = NONE], "SENTINEL") \/ Ok(w, "SENTINEL")
    ELSE Ok(w, raw)

\* Rebuild from the table; a locked table leaves it empty.
BloomSync(w, Ok(_, _), Raise(_, _)) ==
    Ok([w EXCEPT !.bloom = (w.db # NONE)], NONE) \/ Ok([w EXCEPT !.bloom = FALSE], NONE)

\* State left by __init__: rows from earlier runs (expired ones survive a
\* locked cleanup), a filter that may have missed them, an empty memory tier.
CacheStart == [db : {NONE, "keep", "ttl", "expired", "corrupt"}, bloom : BOOLEAN]

\* Environment: time passes between calls; ttl entries may expire.
Aged(w) ==
    {[w EXCEPT !.mem = IF a /\ w.mem = "ttl" THEN "expired" ELSE w.mem,
               !.db = IF b /\ w.db = "ttl" THEN "expired" ELSE w.db]
        : a \in BOOLEAN, b \in BOOLEAN} \ {w}
=============================================================================
