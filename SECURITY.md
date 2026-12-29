# Security

Version 0.1 is experimental. Do not rely on it to protect data from another process with access to your operating-system account.

Report a suspected vulnerability privately through the repository's private vulnerability reporting feature if it is enabled. Otherwise ask the maintainer for a private channel without including reproduction details. Do not post credentials, logs, real memory exports, or session identifiers in public issues. Use synthetic examples.

The owner runs the outbound gate with a local denylist before publishing. Missing private policy blocks publication. Scans report rule names and positions, not matching text. Generic CI checks do not use private policy and do not authorize a release.

The gate is not proof that content is safe. It can miss paraphrased private facts, partial names, unlabelled secrets (including raw keys that resemble ordinary hashes), text in images, and unfamiliar, nested or encrypted encodings. Existing binary files are not rescanned by the publisher when unchanged. Review the exact release yourself.

Automated publication accepts only relative paths and UTF-8 change data. The host fetches the approved public base into a fresh private repository, checks protected paths, scans the change data, runs tests in a read-only network-isolated export, creates the commit, and verifies the remote ref after pushing. Issue and PR text need the same explicit host authorization. The release ships no GitHub issue or PR adapter. An integration must fetch the complete event timeline and trusted edit metadata; an owner-applied label or an issue-and-revision-bound private host record allows work, never the bot's identity alone.

Local storage is not encrypted by Whetstone. Keep the data directory private and out of Git. Do not use credentials or sensitive content as action backup values. A sandbox contains model CLI runs but still gives each CLI its own login and limited provider network access. Approved numeric summaries and source provided to the model can leave the machine. A model response, issue, or pull request can never grant itself authority.
