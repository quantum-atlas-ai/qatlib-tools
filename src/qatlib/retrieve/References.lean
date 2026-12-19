/- Collect type and value references separately from the imported environment. -/
open Lean in
#eval show MetaM Unit from do
  let targets : Array String := __MODULES__
  let env ← getEnv
  for modName in env.header.moduleNames, data in env.header.moduleData do
    unless targets.contains modName.toString do continue
    for name in data.constNames do
      if isPrivateName name then continue
      let some c := env.find? name | continue
      let body := c.value? (allowOpaque := true)
      let statement := (← Meta.ppExpr c.type).pretty
      let row := Json.mkObj [("module", toJson modName.toString), ("fqn", toJson name.toString),
        ("type", toJson statement), ("type_refs", toJson (c.type.getUsedConstants.map Name.toString)),
        ("body_refs", toJson (body.map fun e => e.getUsedConstants.map Name.toString)),
        ("kind", toJson (if c.isTheorem then "proof" else "value"))]
      IO.println ("QATLIB_REFERENCE " ++ row.compress)
