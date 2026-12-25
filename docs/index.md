# Cyclotron

A general classification and decision engine. A cyclotron learns a recurring decision (is this item relevant, does this message need a person, is this lead qualified) from reviewer feedback and steers itself between reviews.

Cyclotron is not a newsroom. Papyrus, a semi-automated newsroom, is one application that calls Cyclotron and only one example of how to use it. News-specific behavior belongs in Papyrus's adapter, not in the engine, its prompts or its lab.

Start here:

- [Using Cyclotron](using-cyclotron.md): set up and run a cyclotron for a decision that recurs.
- [Embed a cyclotron in an application](embedding.md): open a store, run cycles, and show reviewers what it is doing.
- [Glossary](glossary.md): one word per concept, used across the engine, console and docs.
- [Standing runs](standing-runs.md) and the [decision contract](decision-contract.md): how a hosted cyclotron is deployed and called.
- [Cyclotron is a general decision engine](general-decision-engine.md): design for review, renaming the publication-specific contract, routes and lab copy to bindings and standing runs.
- [Remote login for the Cyclotron CLI](cli-remote-login.md): plan for `cyclotron login --remote`, secure storage and renewal, working the same way as the Papyrus CLI.
- [One CLI login for every Anthus product](shared-cli-auth.md): design for the shared login library and broker in a new public AnthusAI repository, used by Cyclotron, Papyrus, Auritus and later Chatticus.

The sidebar lists every page.
