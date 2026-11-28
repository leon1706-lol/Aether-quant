import Mathlib.Algebra.Order.Field.Rat
import Mathlib.Tactic.NormNum

/-!
# `evaluation/stack_diagnostics.py`

V6.7.2's diagnostics, the exact parts: which epoch a resample of the validation dates would choose (the first epoch with the
highest mean IC over the path's dates), the share of dates a head has no spread (variance under 1e-8, a standard deviation under
1e-4), the share of a direction head's rows above 0.5, a gate's mean weight per expert and the share of rows one expert takes
above 0.9. The entropy (a logarithm) and the standard deviations themselves are not modelled.
-/

namespace AetherFormal.StackDiagnostics

def mean (xs : List ℚ) : ℚ := xs.sum / xs.length

/-- The first index of the largest value (0 for an empty list). -/
def argmaxFirst (xs : List ℚ) : Nat :=
  (xs.zipIdx.foldl (fun (best : Option (ℚ × Nat)) (x : ℚ × Nat) =>
    match best with
    | none => some x
    | some b => if b.1 < x.1 then some x else some b) none).elim 0 Prod.snd

theorem argmaxFirst_nil : argmaxFirst [] = 0 := by
  simp [argmaxFirst]

/-- For each path of date indices, the epoch row whose mean over those dates is highest. -/
def epochWins (matrix : List (List ℚ)) (paths : List (List Nat)) : List Nat :=
  paths.map (fun p => argmaxFirst (matrix.map (fun row => mean (p.map (fun i => row.getD i 0)))))

theorem epochWins_nil (matrix : List (List ℚ)) : epochWins matrix [] = [] := rfl

/-- The population variance of one date's outputs. -/
def variance (xs : List ℚ) : ℚ := mean (xs.map (fun x => (x - mean xs) ^ 2))

/-- The share of dates whose spread is flat (variance under 1e-8). -/
def flatShare (dates : List (List ℚ)) : ℚ :=
  ((dates.filter (fun xs => decide (variance xs < 1 / 100000000))).length : ℚ) / dates.length

theorem flat_constant_date (x : ℚ) : variance [x, x] = 0 := by
  simp [variance, mean]

/-- The share of rows above 0.5. -/
def positiveRate (xs : List ℚ) : ℚ := ((xs.filter (fun x => decide (1 / 2 < x))).length : ℚ) / xs.length

/-- A gate's mean weight per expert over its rows. -/
def utilisation (rows : List (List ℚ)) (k : Nat) : List ℚ :=
  (List.range k).map (fun j => mean (rows.map (fun r => r.getD j 0)))

/-- The share of rows whose largest weight is above 0.9. -/
def dominatedShare (rows : List (List ℚ)) : ℚ :=
  ((rows.filter (fun r => decide (9 / 10 < r.foldl max 0))).length : ℚ) / rows.length

end AetherFormal.StackDiagnostics
