module

import $module

-- Compute, copy, and uncompute using a reversible circuit and its inverse.
example (g c : Nat) : 2 * g + c = g + c + g :=
  Qatlib.Concepts.QuantumCircuit.Bennett.bennett_gate_count g c
