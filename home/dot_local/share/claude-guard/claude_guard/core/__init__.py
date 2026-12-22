"""The guard's rewritten core: each stage takes the previous stage's type and nothing else.

    syntax -> commands -> invocation -> effects -> policy

Nothing outside `claude-guard core` calls it. The hooks run the modules one folder up.
"""
