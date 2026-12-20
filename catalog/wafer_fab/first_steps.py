from sys import argv
from optpilot import simcraft
from optpilot.definition_store import register_definition, read_definition
from catalog.wafer_fab import model_copy

if __name__ == "__main__":
    # Read the interface from a copy of the trusted model.
    with model_copy(argv[1]) as (folder, name):
        with simcraft.load_project(folder) as model:
            interface = simcraft.describe(model)["interface"]

    # Save one version, then read it back by ID.
    store = "demo-store"
    saved = register_definition(
        store, interface, artifact_id=name + ":interface"
    )
    ref = saved["ref"]
    spec = read_definition(store, ref)["document"]["spec"]
    print(ref)
    print(sorted(spec["operations"]))
    print(sorted(spec["events"]))

    # When can we dispatch a vehicle, and what must we send?
    assign_oht = spec["operations"]["assign_oht"]
    print(assign_oht["call_mode"])
    print(assign_oht["arguments_schema"]["required"])
