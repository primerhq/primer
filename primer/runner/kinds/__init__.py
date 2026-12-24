"""One module per kind of workspace this machine can run.

``primer.runner.workspaces.MachineWorkspaces`` keeps the record, the per-id locks and the order of the steps, and
picks the driver here by the record's kind (a known id) or the template's backend kind (a new id). Only
``container`` has a driver now; a template of another kind gets the same refusal it gets today.
"""