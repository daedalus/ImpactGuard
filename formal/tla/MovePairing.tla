------------------------- MODULE MovePairing -------------------------
(* compare_signatures._pair_moved_symbols over every (old, new) pair of *)
(* snapshots on a small universe: dirs x files x qualnames (see the two cfgs).        *)
(* Pure function: no concurrency or lifecycle; Done is a stutter state.  *)
(* The Lean proof tools/lean/MoveSpec.lean covers the unbounded case.    *)
EXTENDS Naturals, FiniteSets

CONSTANTS Dirs, Files, Quals

Syms == Dirs \X Files \X Quals
Dir(s) == s[1]
File(s) == s[2]
Qual(s) == s[3]

VARIABLES old, new, done

Removed == old \ new
Added == new \ old

Cand(o) == {n \in Added : Dir(n) = Dir(o) /\ Qual(n) = Qual(o) /\ File(n) # File(o)}
Claims(n) == Cardinality({o \in Removed : n \in Cand(o)})

Pairs == {<<o, n>> \in Removed \X Added :
            Cand(o) = {n} /\ Claims(n) = 1}

PairedOld == {p[1] : p \in Pairs}
PairedNew == {p[2] : p \in Pairs}

\* Snapshot after the rewrite old[new_fq] = old.pop(old_fq).
OldRewritten == (old \ PairedOld) \cup PairedNew

Init == /\ old \in SUBSET Syms
        /\ new \in SUBSET Syms
        /\ done = FALSE

Next == done' = TRUE /\ UNCHANGED <<old, new>>

Spec == Init /\ [][Next]_<<old, new, done>>

\* ── safety invariants ───────────────────────────────────────────────────

Sound == \A p \in Pairs :
    /\ p[1] \in old /\ p[1] \notin new
    /\ p[2] \in new /\ p[2] \notin old
    /\ Dir(p[1]) = Dir(p[2]) /\ Qual(p[1]) = Qual(p[2])
    /\ File(p[1]) # File(p[2])

Functional == \A p, q \in Pairs : p[1] = q[1] => p[2] = q[2]

Injective == \A p, q \in Pairs : p[2] = q[2] => p[1] = q[1]

AmbiguousUnpaired == \A o \in Removed : Cardinality(Cand(o)) >= 2 => o \notin PairedOld

ContestedUnpaired == \A n \in Added : Claims(n) >= 2 => n \notin PairedNew

OtherDirUnpaired == \A p \in Removed \X Added : Dir(p[1]) # Dir(p[2]) => p \notin Pairs

\* The rewrite overwrites no old entry and keeps the snapshot size.
NoOverwrite == PairedNew \cap old = {} /\ Cardinality(OldRewritten) = Cardinality(old)

\* After the rewrite, a removal is reported iff it was not paired.
RemainingExact == (OldRewritten \ new) = (Removed \ PairedOld)
                  /\ (new \ OldRewritten) = (Added \ PairedNew)

\* Moved symbols leave the add/remove report and enter the shared comparison.
MovedShared == PairedNew \subseteq (OldRewritten \cap new)

TypeOK == old \subseteq Syms /\ new \subseteq Syms
=======================================================================
