/-
Move pairing of compare_signatures._pair_moved_symbols.

A symbol is (dir, file, qual): fqname "dir/file:qual" with the path split in
directory and file name.  `old`/`new` are the symbol lists of the two
snapshots (dict keys, so Nodup is not needed by the proofs).

Check:  lean tools/lean/MoveSpec.lean
-/

structure Sym where
  dir : Nat
  file : Nat
  qual : Nat
  deriving DecidableEq

namespace MoveSpec

variable (old new : List Sym)

def removed : List Sym := old.filter fun s => s ∉ new
def added : List Sym := new.filter fun s => s ∉ old

/-- Added symbols with the same qualname, same directory, different file. -/
def cand (o : Sym) : List Sym :=
  (added old new).filter fun n =>
    n.dir = o.dir ∧ n.qual = o.qual ∧ n.file ≠ o.file

/-- Number of removed symbols that list `n` as a candidate. -/
def claims (n : Sym) : Nat :=
  ((removed old new).filter fun o => n ∈ cand old new o).length

def pairs : List (Sym × Sym) :=
  (removed old new).filterMap fun o =>
    match cand old new o with
    | [n] => if claims old new n = 1 then some (o, n) else none
    | _ => none

variable {old new}

theorem mem_pairs {o n : Sym} :
    (o, n) ∈ pairs old new ↔
      o ∈ removed old new ∧ cand old new o = [n] ∧ claims old new n = 1 := by
  simp only [pairs, List.mem_filterMap]
  constructor
  · rintro ⟨o', ho', h⟩
    revert h
    split
    · rename_i m hm
      split
      · rename_i hc
        intro h
        cases h
        exact ⟨ho', hm, hc⟩
      · intro h; cases h
    · intro h; cases h
  · rintro ⟨ho, hc, hn⟩
    exact ⟨o, ho, by simp [hc, hn]⟩

theorem mem_cand {o n : Sym} :
    n ∈ cand old new o ↔
      (n ∈ new ∧ n ∉ old) ∧ n.dir = o.dir ∧ n.qual = o.qual ∧ n.file ≠ o.file := by
  simp only [cand, added, List.mem_filter, decide_eq_true_eq]

/-- Soundness: a pair is a real removal and a real addition, in the same
directory and qualname, in different files. -/
theorem sound {o n : Sym} (h : (o, n) ∈ pairs old new) :
    (o ∈ old ∧ o ∉ new) ∧ (n ∈ new ∧ n ∉ old) ∧
      o.dir = n.dir ∧ o.qual = n.qual ∧ o.file ≠ n.file := by
  obtain ⟨ho, hc, -⟩ := mem_pairs.mp h
  have hn : n ∈ cand old new o := by simp [hc]
  obtain ⟨⟨h1, h2⟩, h3, h4, h5⟩ := mem_cand.mp hn
  simp only [removed, List.mem_filter, decide_eq_true_eq] at ho
  exact ⟨ho, ⟨h1, h2⟩, h3.symm, h4.symm, fun e => h5 e.symm⟩

/-- Different directory: never paired (falsification). -/
theorem other_dir_unpaired {o n : Sym} (hd : o.dir ≠ n.dir) :
    (o, n) ∉ pairs old new := fun h => hd (sound h).2.2.1

/-- Rewriting `old[n] := old.pop(o)` overwrites no old entry and drops a
removed one. -/
theorem no_overwrite {o n : Sym} (h : (o, n) ∈ pairs old new) :
    n ∉ old ∧ o ∉ new := ⟨(sound h).2.1.2, (sound h).1.2⟩

/-- Each old symbol has at most one partner. -/
theorem functional {o n₁ n₂ : Sym}
    (h₁ : (o, n₁) ∈ pairs old new) (h₂ : (o, n₂) ∈ pairs old new) : n₁ = n₂ := by
  have c₁ := (mem_pairs.mp h₁).2.1
  have c₂ := (mem_pairs.mp h₂).2.1
  rw [c₁] at c₂
  exact List.cons.inj c₂ |>.1

/-- Each new symbol has at most one partner. -/
theorem injective {o₁ o₂ n : Sym}
    (h₁ : (o₁, n) ∈ pairs old new) (h₂ : (o₂, n) ∈ pairs old new) : o₁ = o₂ := by
  obtain ⟨r₁, c₁, k⟩ := mem_pairs.mp h₁
  obtain ⟨r₂, c₂, -⟩ := mem_pairs.mp h₂
  have m₁ : o₁ ∈ (removed old new).filter fun o => n ∈ cand old new o := by
    simp [List.mem_filter, c₁, r₁]
  have m₂ : o₂ ∈ (removed old new).filter fun o => n ∈ cand old new o := by
    simp [List.mem_filter, c₂, r₂]
  unfold claims at k
  obtain ⟨a, ha⟩ := List.length_eq_one_iff.mp k
  rw [ha] at m₁ m₂
  simp at m₁ m₂
  exact m₁.trans m₂.symm

/-- Ambiguous target: not paired, stays REMOVED. -/
theorem ambiguous_unpaired {o : Sym} (h : 2 ≤ (cand old new o).length) :
    ∀ n, (o, n) ∉ pairs old new := by
  intro n hp
  have := (mem_pairs.mp hp).2.1
  rw [this] at h
  simp at h

/-- Contested target: not paired when another removal also claims it. -/
theorem contested_unpaired {o n : Sym} (h : 2 ≤ claims old new n) :
    (o, n) ∉ pairs old new := by
  intro hp
  have := (mem_pairs.mp hp).2.2
  omega

open Classical in
/-- Unpaired removals are exactly what stays reported as REMOVED. -/
noncomputable def remaining : List Sym :=
  (removed old new).filter fun o => ¬ ∃ n, (o, n) ∈ pairs old new

end MoveSpec
