# BedJet deployment status

Call a change deployed only after verifying both conditions.

1. The pull request containing the change has merged into `main`.
2. The live BedJet Pi is running `bedjet.service` from that `main` revision or a later `main` revision that still contains the change.

A local edit, an open PR, a merge alone, or unmerged code running on the Pi does not qualify. Report only what you verified, such as “PR open” or “merged into `main`, live revision unverified.”
