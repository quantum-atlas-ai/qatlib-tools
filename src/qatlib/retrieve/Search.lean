/- Search runs inside a disposable consumer. The original consumer is replayed separately. -/
namespace QatlibSearch
open Lean Meta Elab Tactic

private meta def goalsJson : TacticM (Array String) := do
  (← getUnsolvedGoals).toArray.mapM fun g => do return (← ppGoal g).pretty

private meta def optionsFor (names : Array String) : TacticM (Array String) := withMainContext do
  let goal ← getMainGoal
  let type ← instantiateMVars (← goal.getType)
  let head := type.getAppFn.constName?
  let constants := type.getUsedConstantsAsSet
  let env ← getEnv
  let mut candidates := #[]
  for name in names do
    let some info := env.find? name.toName | continue
    let (score, backwards) ← forallTelescopeReducing info.type fun xs result => do
      let priority := if result.getAppFn.constName? == head then 4 else 0
      let score := result.getUsedConstants.foldl (fun n c => if constants.contains c then n+1 else n) priority
      -- An inverse rewrite with parameters missing from its pattern can
      -- introduce arbitrary metavariables instead of matching the target.
      let backwards := match result.eq? with
        | some (_, lhs, rhs) => !xs.any fun x =>
          lhs.containsFVar x.fvarId! && !rhs.containsFVar x.fvarId!
        | none => false
      return (score, backwards)
    candidates := candidates.push (name, score, backwards)
  let ranked := candidates.qsort (fun a b => a.2.1 > b.2.1)
  let names := ranked.map Prod.fst
  let mut actions := #[]
  -- Try specializations already present in the goal, e.g. applying a
  -- universally quantified law to a transformed local variable.
  let args ← IO.mkRef (#[] : Array String)
  type.forEach fun e => do
    if e.isApp && e.appArg!.isFVar && !e.hasLooseBVars && e.getAppFn.isConst then
      let domain ← inferType e.appArg!
      if (← args.get).size < 3 && !domain.isSort && (← isDefEq (← inferType e) domain) then
        let text := (← ppExpr e).pretty
        if text.length < 100 && !(← args.get).contains text then
          args.modify (·.push text)
  -- Finish cheap alternatives for a close conclusion before attempting
  -- unification with a less relevant, potentially expensive definition.
  for name in names do
    actions := actions.push ("apply " ++ name)
    for arg in (← args.get) do
      actions := actions.push ("simpa using " ++ name ++ " (" ++ arg ++ ")")
    actions := actions.push ("rw [" ++ name ++ "]")
  for (name, _, backwards) in ranked do
    if backwards then actions := actions.push ("rw [← " ++ name ++ "]")
  return actions

private meta def visit (choices : Array String) (budget : IO.Ref Nat)
    (path : Array Json) : Nat → TacticM (Option (Array Json))
  | 0 => pure none
  | depth + 1 => do
    let before ← goalsJson
    let g ← getMainGoal
    let next := if path.isEmpty then choices else #["assumption", "rfl", "simp"] ++ choices
    for action in next do
      if (← budget.get) == 0 then return none
      budget.modify (· - 1)
      let state ← saveState
      try
        let .ok stx := Parser.runParserCategory (← getEnv) `tactic action | continue
        withoutRecover <| evalTactic stx
        let after ← goalsJson
        if after != before && !(path.any fun p => (p.getObjVal? "before").toOption == some (toJson after)) then
          let instantiation ← g.withContext do
            withOptions (fun o => o.setBool `pp.explicit (action.startsWith "apply ")) do
              return (← ppExpr (← instantiateMVars (mkMVar g))).pretty
          let step := Json.mkObj [("tactic", toJson action), ("before", toJson before),
            ("after", toJson after), ("term", toJson instantiation)]
          let trail := path.push step
          IO.println ("QATLIB_PATH " ++ (toJson trail).compress)
          if after.isEmpty then return some trail
          if let some answer ← visit choices budget trail depth then
            return some answer
      catch _ => pure ()
      state.restore
    return none

elab "qatlib_goal" : tactic => do
  let names : Array String := __NAMES__
  let original ← getMainGoal
  let actions ← optionsFor names
  IO.println ("QATLIB_TARGET " ++ (toJson (← goalsJson)).compress)
  let budget ← IO.mkRef (__ATTEMPTS__ : Nat)
  if let some answer ← visit actions budget #[] __DEPTH__ then
    let proof ← instantiateMVars (mkMVar original)
    let constants := proof.getUsedConstantsAsSet
    let used := names.filter fun n => constants.contains n.toName
    IO.println ("QATLIB_USED " ++ (toJson used).compress)
    IO.println ("QATLIB_RESULT_PATH " ++ (toJson answer).compress)
  else
    throwError "no closing application within this budget"

end QatlibSearch
