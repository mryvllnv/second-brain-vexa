"""
hermes -- the post-meeting summary pipeline: resolve a finished Teams meeting via Microsoft Graph
(graph_meetings.py), fetch its recording, and turn it into a summary using this project's own
ASR/summarizer (pipeline.py). Named after the original open-source Hermes teams_pipeline plugin
this design was adapted from -- see pipeline.py's module docstring for the full lineage.

Kept separate from the sibling `teams/` package on purpose: `teams/` is Graph channel-messaging
plumbing (post/edit a message) and the poller loop that ties everything together; `hermes/` is the
actual "meeting -> summary" logic, with no dependency on how (or whether) the result gets posted
anywhere. `teams/workflow.py` is the only thing that imports both.
"""
