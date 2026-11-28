import Mathlib.Algebra.Order.Field.Basic
import Mathlib.Algebra.Order.Field.Rat
import Mathlib.Data.Rat.Floor
import Mathlib.Tactic.Linarith
import Mathlib.Tactic.NormNum

/-!
# `evaluation/stack_round.py`

V6.7.2's pre-registered verdicts and the exact parts of its statistics. R-STACK1 keeps a trial only when its mean class IC clears every
bar by 0.01, so no trial passes against itself; R-INSTALL4 installs only on a passed IC test, a clean Lean run, a Sharpe within the
band of the pin and a drawdown of at most 15%, and the band is never wider than its cap. The stationary bootstrap's paths stay
inside the series; a table score is the mean of the date's percentile ranks (ties averaged); the bootstrap's percentiles
interpolate linearly between the sorted path means. A missing number fails its clause.
-/

set_option linter.unusedSectionVars false

namespace AetherFormal.StackRules

variable {α : Type*} [Field α] [LinearOrder α] [IsStrictOrderedRing α]

/-- The mean of the four classes' IC; none unless every class has one. -/
def meanClass : List (Option α) → Option α
  | [some a, some b, some c, some d] => some ((a + b + c + d) / 4)
  | _ => none

/-- How many classes have an IC of at least 0. -/
def nonNegative (xs : List (Option α)) : Nat :=
  (xs.filter (fun x => match x with | some v => decide (0 ≤ v) | none => false)).length

/-- (i)/(ii): the mean clears every bar by 0.01; no bar, or a missing bar or mean, fails. -/
def marginOk (mean : Option α) (bars : List (Option α)) : Bool :=
  match mean with
  | some m => !bars.isEmpty && bars.all (fun b => match b with | some x => decide (x + 1 / 100 ≤ m) | none => false)
  | none => false

def tOk : Option α → Bool
  | some x => decide (2 ≤ x)
  | none => false

/-- A trial survives when all three clauses hold. -/
def survives (classIc : List (Option α)) (bars : List (Option α)) (t : Option α) : Bool :=
  marginOk (meanClass classIc) bars && decide (3 ≤ nonNegative classIc) && tOk t

/-- No trial passes against itself: a mean equal to its bar is 0.01 short. -/
theorem never_beats_itself (m : α) : marginOk (some m) [some m] = false := by
  simp [marginOk]

theorem no_bar_fails (m : Option α) : marginOk m [] = false := by
  cases m <;> simp [marginOk]

/-- R-INSTALL4 (a): the 5th percentile of the daily IC difference above 0, and three classes non-negative. -/
def icTest (p05 : Option α) (nonNeg : Nat) : Bool :=
  (match p05 with | some p => decide (0 < p) | none => false) && decide (3 ≤ nonNeg)

/-- The band: the bootstrap SE, never wider than its cap. -/
def capBand (se cap : α) : α := min cap se

theorem band_le_cap (se cap : α) : capBand se cap ≤ cap := min_le_left _ _

/-- R-INSTALL4: (a), a completed run with a clean engine log, Sharpe ≥ 0.571 − band, drawdown ≤ 15%. -/
def install (icPassed completed clean : Bool) (sharpe band dd : Option α) : Bool :=
  icPassed && completed && clean &&
  (match sharpe, band with
    | some s, some b => decide (571 / 1000 - b ≤ s)
    | _, _ => false) &&
  (match dd with
    | some d => decide (d ≤ 3 / 20)
    | none => false)

theorem install_needs_the_ic (completed clean : Bool) (sharpe band dd : Option α) : install false completed clean sharpe band dd = false := by
  simp [install]

theorem install_needs_a_clean_run (icPassed : Bool) (sharpe band dd : Option α) : install icPassed true false sharpe band dd = false := by
  simp [install]

/-- With the band at most its 0.05 cap, an installed Sharpe is at least 0.521. -/
theorem installed_sharpe_floor (s b : α) (hb : b ≤ 1 / 20) (h : 571 / 1000 - b ≤ s) : 521 / 1000 ≤ s := by
  linarith

/-- R-EX1: the new example model replaces the old at +0.01 or better. -/
def exampleAdopt : Option α → Option α → Bool
  | some old, some new => decide (old + 1 / 100 ≤ new)
  | _, _ => false

theorem example_never_beats_itself (x : α) : exampleAdopt (some x) (some x) = false := by
  simp [exampleAdopt]

/-- `a` ranks ahead of `b`: a higher IC, or the same IC and a smaller name. -/
def ahead (a b : Nat × α) : Bool := decide (b.2 < a.2) || (decide (a.2 = b.2) && decide (a.1 < b.1))

/-- The family winner: among confirmed entries with an IC, the one ranked first. -/
def winner (entries : List (Nat × Option α × Bool)) : Option Nat :=
  let candidates := entries.filterMap (fun e => if e.2.2 then e.2.1.map (fun x => (e.1, x)) else none)
  (candidates.foldl (fun acc a => match acc with | none => some a | some b => if ahead a b then some a else some b) none).map Prod.fst

theorem winner_nil : winner ([] : List (Nat × Option α × Bool)) = none := by
  simp [winner]

/-- One step of a stationary bootstrap path: a jump takes its start, else the next index, wrapping at `n`. -/
def pathStep (n prev start : Nat) (jump : Bool) : Nat := if jump then start else (prev + 1) % n

def pathFrom (n prev : Nat) : List Nat → List Bool → List Nat
  | s :: ss, j :: js => let x := pathStep n prev s j; x :: pathFrom n x ss js
  | _, _ => []

/-- A path: step 0 takes its start. -/
def path (n : Nat) : List Nat → List Bool → List Nat
  | s :: ss, _ :: js => s :: pathFrom n s ss js
  | _, _ => []

/-- A step never leaves the series. -/
theorem pathStep_lt (n prev start : Nat) (jump : Bool) (hn : 0 < n) (hs : start < n) : pathStep n prev start jump < n := by
  cases jump
  · simpa [pathStep] using Nat.mod_lt (prev + 1) hn
  · simpa [pathStep] using hs

end AetherFormal.StackRules

namespace AetherFormal.StackRules.Exact

/-- A date's percentile rank of `x` among `xs`, ties averaged (pandas `rank(pct=True)`). -/
def pctRank (xs : List ℚ) (x : ℚ) : ℚ :=
  (((xs.filter (fun y => decide (y < x))).length : ℚ) + (((xs.filter (fun y => decide (y = x))).length : ℚ) + 1) / 2) / xs.length

/-- A table score: the mean over the heads of the row's percentile rank in its date. -/
def tableScore (heads : List (List ℚ)) (row : Nat) : ℚ :=
  (heads.map (fun xs => pctRank xs (xs.getD row 0))).sum / heads.length

theorem pctRank_singleton (x : ℚ) : pctRank [x] x = 1 := by
  simp [pctRank]

/-- The mean of a series. -/
def valuesMean (values : List ℚ) : ℚ := values.sum / values.length

/-- The sample variance (n − 1). -/
def sampleVar (xs : List ℚ) : ℚ := (xs.map (fun x => (x - valuesMean xs) ^ 2)).sum / ((xs.length : ℚ) - 1)

/-- The annualised Sharpe squared, mean² / variance × periods (the square root is not modelled; its sign is the mean's). -/
def sharpeSq (xs : List ℚ) (periods : ℚ) : ℚ := valuesMean xs ^ 2 / sampleVar xs * periods

theorem sharpeSq_nonneg (xs : List ℚ) (periods : ℚ) (hv : 0 ≤ sampleVar xs) (hp : 0 ≤ periods) : 0 ≤ sharpeSq xs periods := by
  unfold sharpeSq
  positivity

/-- The mean of the values a path visits. -/
def pathMean (values : List ℚ) (p : List Nat) : ℚ := (p.map (fun i => values.getD i 0)).sum / p.length

/-- numpy's linear percentile `q` of `xs` (0 ≤ q ≤ 100). -/
def percentile (xs : List ℚ) (q : ℚ) : ℚ :=
  let sorted := xs.mergeSort (fun a b => decide (a ≤ b))
  let pos := q / 100 * ((sorted.length : ℚ) - 1)
  let lo := pos.floor.toNat
  let frac := pos - lo
  let a := sorted.getD lo 0
  let b := sorted.getD (lo + 1) a
  a + frac * (b - a)

theorem percentile_singleton (x q : ℚ) : percentile [x] q = x := by
  have h : (Rat.floor 0).toNat = 0 := by decide
  simp [percentile, h]

end AetherFormal.StackRules.Exact
