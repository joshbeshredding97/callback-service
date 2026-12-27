# Preliminary replay output: do not rely on it yet

`execution.json` was written while the replay could not fetch trades for markets older than Kalshi's
historical cutoff (14 November). Those attempts were counted as misses, so the entry-chase, stop-loss and
take-profit settings "chosen" there are unreliable. To be rerun after `replay.Prints` is fixed.
